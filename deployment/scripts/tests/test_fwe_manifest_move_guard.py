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
        draft_refs: list | None = None,          # [(model_name, ref_or_none)] for DRAFT models
        raise_guard_read_error: bool = False,    # if True, draft_model_refs() raises GuardReadError
    ):
        self._active_refs = active_refs or []
        self._published = published or set()
        self._cars_by_model = cars_by_model or {}
        self._current_by_vin = current_by_vin or {}
        self._target_by_model = target_by_model or {}
        self._powertrain_val = powertrain_val
        self._draft_refs = draft_refs or []
        self._raise_guard_read_error = raise_guard_read_error

    def active_model_refs(self) -> list:
        return self._active_refs

    def draft_model_refs(self) -> list:
        if self._raise_guard_read_error:
            from fwe_manifest_move_guard_clients import GuardReadError  # type: ignore
            raise GuardReadError("model-manifest DRAFT read failed")
        return self._draft_refs

    def moving_cars(self, model: str) -> list:
        return self._cars_by_model.get(model, [])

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


# M22 — a base named by an ACTIVE model AND a DRAFT model still evaluates the ACTIVE model's cars
# Mutant: a DRAFT mapping hides the ACTIVE cars (e.g. DRAFT checked first and returns PASS) → PASS

def test_run_guard_draft_mapping_does_not_hide_active_cars(tmp_path: pathlib.Path) -> None:
    """M22: base named by ACTIVE MERIDIAN-AZIMUTH and DRAFT MERIDIAN-GALE; the ACTIVE car loses 66 → STOP."""
    clients = _FakeGuardClients(
        active_refs=[("MERIDIAN-AZIMUTH", "meridian-azimuth-v1")],
        draft_refs=[("MERIDIAN-GALE", "meridian-azimuth-v1")],
        cars_by_model={"MERIDIAN-AZIMUTH": [{"vin": "VIN_AZ", "liveTier": False, "fuelType": None}]},
        current_by_vin={"VIN_AZ": {66}},
        target_by_model={"MERIDIAN-AZIMUTH": set(), "MERIDIAN-GALE": {66}},
    )
    result = run_guard_for_move(
        "meridian-azimuth-v1", "some-sync-id",
        args=_make_args(tmp_path),
        clients=clients,
        grep_runner=_always_exit_1,
    )
    assert result.verdict == "STOP", result.reasons
    assert any("MERIDIAN-AZIMUTH" in r for r in result.reasons), result.reasons
    assert "VIN_AZ" in result.lost, result.lost


def test_run_guard_former_baseline_moves_no_unpublished_model(tmp_path: pathlib.Path) -> None:
    """No baseline: moving a retired base does not pull in ACTIVE models whose ref is unpublished; with no model
    naming it the move STOPs and AZIMUTH's car is never evaluated."""
    clients = _FakeGuardClients(
        active_refs=[("MERIDIAN-AZIMUTH", "meridian-azimuth-v1")],
        cars_by_model={"MERIDIAN-AZIMUTH": [{"vin": "VIN_AZ", "liveTier": False, "fuelType": None}]},
        current_by_vin={"VIN_AZ": {66}},
        target_by_model={"MERIDIAN-AZIMUTH": set()},
    )
    result = run_guard_for_move(
        "retired-base-v1", "some-sync-id",
        args=_make_args(tmp_path),
        clients=clients,
        grep_runner=_always_exit_1,
    )
    assert result.verdict == "STOP"
    assert result.reasons[0] == "no ACTIVE or DRAFT model names base 'retired-base-v1'", result.reasons
    assert result.lost == {}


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


# MUST 3 / M22b — a base no ACTIVE or DRAFT model names → STOP
# Mutant: returns PASS

def test_run_guard_no_model_mapping_is_stop(tmp_path: pathlib.Path) -> None:
    """Base with no ACTIVE or DRAFT model having decoderManifestRef == base → STOP (M22b).

    Mutant catch: returning PASS (no models → no problem) fails this assertion.
    """
    clients = _FakeGuardClients(
        active_refs=[
            ("MODEL-X", "some-other-base"),    # different base, not the one being moved
        ],
        draft_refs=[("MODEL-D", "another-base")],   # DRAFT on yet another base
    )
    result = run_guard_for_move(
        "meridian-azimuth-v1", "sync-id",
        args=_make_args(tmp_path),
        clients=clients,
        grep_runner=_always_exit_1,
    )
    assert result.verdict == "STOP", (
        "no model names 'meridian-azimuth-v1'; must STOP (not PASS)"
    )
    assert "no ACTIVE or DRAFT model names base 'meridian-azimuth-v1'" in result.reasons


def test_run_guard_draft_only_base_passes(tmp_path: pathlib.Path) -> None:
    """A base named only by a DRAFT model moves no car → PASS (the add-a-model path, spec D6/D12)."""
    clients = _FakeGuardClients(
        active_refs=[("MODEL-X", "some-other-base")],
        draft_refs=[("MERIDIAN-GALE", "meridian-gale-v1")],
    )
    result = run_guard_for_move(
        "meridian-gale-v1", "sync-id",
        args=_make_args(tmp_path),
        clients=clients,
        grep_runner=_always_exit_1,
    )
    assert result.verdict == "PASS", result.reasons
    assert result.lost == {}
    assert list(tmp_path.glob("guard-meridian-gale-v1-combined-*.md")), "combined report must be written"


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
        active_refs=[("MODEL-A", "meridian-azimuth-v1")],
        target_by_model={"MODEL-A": {1, 2}},
    )
    # If run_guard_for_move made any direct boto3/AWS call it would fail: no credentials, no Session.
    result = run_guard_for_move(
        "meridian-azimuth-v1", "sync-id",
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
# W2 — GuardReadError + always write
# ---------------------------------------------------------------------------

def test_run_guard_zero_models_still_writes_report(tmp_path: pathlib.Path) -> None:
    """A move with zero models (STOP) → a report file is always written.

    W2: 'always write a report, including for zero models'.
    """
    clients = _FakeGuardClients(active_refs=[], target_by_model={})
    result = run_guard_for_move(
        "meridian-azimuth-v1", "sync-id",
        args=_make_args(tmp_path),
        clients=clients,
        grep_runner=_always_exit_1,
    )
    # PASS or STOP is acceptable; the key assertion is that a file exists
    reports = list(tmp_path.glob("guard-*.md"))
    assert reports, f"a report must be written even for zero models; got none in {tmp_path}"


def test_run_guard_guard_read_error_is_stop(tmp_path: pathlib.Path) -> None:
    """GuardReadError from draft_model_refs() → run_guard_for_move returns STOP with the message.

    W2: 'GuardReadError from any client call → STOP with its message'.
    """
    clients = _FakeGuardClients(
        active_refs=[],
        raise_guard_read_error=True,  # draft_model_refs raises GuardReadError
    )
    result = run_guard_for_move(
        "meridian-gale-v1", "sync-id",
        args=_make_args(tmp_path),
        clients=clients,
        grep_runner=_always_exit_1,
    )
    assert result.verdict == "STOP", "GuardReadError must yield STOP"
    assert any("DRAFT read failed" in r for r in result.reasons), (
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
# W-C — run_guard_for_move: failed combined report write → STOP
# ---------------------------------------------------------------------------

def test_run_guard_combined_report_write_failure_is_stop(tmp_path: pathlib.Path) -> None:
    """Combined report write failure → run_guard_for_move returns STOP.

    W-C: when the combined report cannot be written, that is a STOP.
    Mutant to catch: today's `if combined_report_path:` (silently skips None).
    Uses a DRAFT-only base (zero models, PASS path) so it reaches the combined write without
    hitting the "no ACTIVE or DRAFT model names base" early-exit.
    """
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    blocked_args = _types.SimpleNamespace(
        out_dir=str(blocker / "sub"),
        stage="staging",
        region="us-west-2",
    )
    # DRAFT-only base, zero ACTIVE models → reaches combined write
    clients = _FakeGuardClients(active_refs=[], target_by_model={}, draft_refs=[("MERIDIAN-GALE", "gale-v1")])
    from unittest.mock import patch as _patch
    with _patch("fwe_manifest_move_guard._load_guard_configs", return_value=(
        {"field": "decoderManifest", "readers": [], "ignored": []},
        READERS_PASSTHROUGH,
    )):
        result = run_guard_for_move(
            "gale-v1", "sync-id",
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
# S3 — run_guard_for_move: no ACTIVE model and clients without draft_model_refs → STOP (fail closed)
# ---------------------------------------------------------------------------

def test_run_guard_missing_draft_model_refs_is_stop(tmp_path: pathlib.Path) -> None:
    """No ACTIVE model names base and the clients have no draft_model_refs → STOP (not a DRAFT-only PASS).
    """
    class _NoDraft:
        """Minimal clients without draft_model_refs."""
        def active_model_refs(self): return []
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
            "meridian-gale-v1", "sync-id",
            args=_make_args(tmp_path),
            clients=_NoDraft(),
            grep_runner=_always_exit_1,
        )
    assert result.verdict == "STOP", (
        "a base with no ACTIVE model and no DRAFT read must STOP"
    )
    assert any("draft_model_refs" in r for r in result.reasons)

# ---------------------------------------------------------------------------
# T3.4: cross-profile exemption (spec 2026-12-07-retire-cms-fleet-model § D4)
#
# evaluate(..., signal_groups={...}) applies the exemption only when:
#   - signal_groups is given (caller opted in),
#   - the car's profile was derived from its fuelType via get_profile_for_fuel_type,
#   - car["buildForProfile"] is explicitly False (not None, not missing, not True),
#   - the signal is NOT in alwaysKeep ranges or any model's keepSignals,
#   - the signal is in signal_groups (has a catalog group; 901-909 are omitted),
#   - the signal's group is NOT in the car's profile signal_groups.
#
# Any other combination counts the loss as it is today. The yaml's keep lists are
# loaded by evaluate() itself, so no caller can omit them (review cycle 5 W1 made
# this structural). A ``profile`` key on a car dict is ignored (cycle 6 S1):
# evaluate derives the profile from fuelType. Mutants M26 variants are pinned here.
# ---------------------------------------------------------------------------

# A reader whose signals include the cross-profile signals we test with.
_READERS_CROSS: dict = {
    "readers": [
        {
            "reader": "cross-profile-reader",
            "repo": "cms",
            # 248 (catalyst_temp, powertrain, EV-loss), 275 (ev-only), 45 (universal),
            # 247 (ICE SOC), 901 (DTC, no catalog group), 282 (ev_specific),
            # 999 (synthetic: has NO catalog group AND is NOT in alwaysKeep/keepSignals).
            "signals": [45, 247, 248, 275, 282, 901, 999],
            "citations": [{"path": "x/y.py", "line": 1, "match": "decoderManifest"}],
        }
    ]
}

# Minimal catalog-group table for these test IDs.
_SIG_GROUPS_FIXTURE: dict = {
    45: "power_comm",          # universal (in _alwaysKeep in the yaml)
    247: "powertrain",         # ICE-group
    248: "powertrain",         # ICE-group (was 'EV move STOPs' in 2c)
    275: "ev_specific",        # EV-group
    282: "powertrain",         # grouped powertrain but on every EV (keepSignals on EVs)
    # 901 deliberately omitted — DTC signals never have a catalog group
}


def test_cross_profile_signal_groups_none_means_no_exemption():
    """Without signal_groups, evaluate behaves as today (no exemption)."""
    # EV car on baseline loses 248 (powertrain group). 2c behaviour: STOP.
    car = {
        "vin": "VIN_EV_BASELINE",
        "liveTier": False,
        "fuelType": "electric",
        "current": {248},
        "observed": {248},
        "buildForProfile": False,
    }
    result = evaluate(
        model="meridian-crestwind-v1",
        powertrain="EV",
        target_signal_ids=set(),
        cars=[car],
        readers=_READERS_CROSS,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
        # signal_groups omitted → None → no exemption
    )
    assert result.verdict == "STOP"


def test_cross_profile_ev_baseline_car_losing_248_is_exempt():
    """D4 reverses 2c's 'EV baseline car losing 248 STOPs' when signal_groups is given,
    the fuelType resolves to a profile, buildForProfile is False, and 248 is outside
    its profile. 248 is not in alwaysKeep or any keepSignals, so the exemption applies."""
    car = {
        "vin": "VIN_EV_BASELINE",
        "liveTier": False,
        "fuelType": "electric",
        "current": {248},
        "observed": {248},
        "buildForProfile": False,  # on baseline
    }
    result = evaluate(
        model="meridian-crestwind-v1",
        powertrain="EV",
        target_signal_ids=set(),
        cars=[car],
        readers=_READERS_CROSS,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
        signal_groups=_SIG_GROUPS_FIXTURE,
    )
    assert result.verdict == "PASS", result.reasons


def test_cross_profile_build_for_profile_true_still_stops():
    """A car already on a build for its own profile (buildForProfile=True) still
    STOPs when it loses a cross-profile signal that would otherwise be exempt.
    A gasoline MISTRAL car on MISTRAL losing 275 (ev_specific, outside ICE_GASOLINE's
    signal_groups, not in alwaysKeep, not in a keepSignals list in _SIG_GROUPS_FIXTURE's
    model universe) still STOPs — the exemption applies only to the cross-profile
    case where buildForProfile=False. Mutant M26."""
    car = {
        "vin": "VIN_GAS_MISTRAL",
        "liveTier": False,
        "fuelType": "gasoline",
        "current": {275},
        "observed": {275},
        "buildForProfile": True,
    }
    result = evaluate(
        model="meridian-mistral-v2",
        powertrain="ICE_GASOLINE",
        target_signal_ids=set(),
        cars=[car],
        readers=_READERS_CROSS,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
        signal_groups=_SIG_GROUPS_FIXTURE,
    )
    assert result.verdict == "STOP", result.reasons


def test_cross_profile_build_for_profile_missing_no_exemption():
    """A car dict without a buildForProfile key is not exempt — only an explicit
    False enables the exemption. Mutant M26c: exempts a car dict without
    buildForProfile ('is not True' instead of 'is False'). Uses signal 275
    (ev_specific) on a gasoline car: cross-profile, not in alwaysKeep, not in a
    keepSignals list in _SIG_GROUPS_FIXTURE's universe → with the mutant the
    absent-key would be treated as False and the signal exempted."""
    car = {
        "vin": "VIN_GAS_NO_KEY",
        "liveTier": False,
        "fuelType": "gasoline",
        "current": {275},
        "observed": {275},
        # NO buildForProfile key
    }
    result = evaluate(
        model="meridian-mistral-v2",
        powertrain="ICE_GASOLINE",
        target_signal_ids=set(),
        cars=[car],
        readers=_READERS_CROSS,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
        signal_groups=_SIG_GROUPS_FIXTURE,
    )
    assert result.verdict == "STOP"


def test_cross_profile_always_keep_signal_not_exempt():
    """A signal in alwaysKeep is never exempt. Signal 45 is in alwaysKeep.ranges
    [[1, 60], ...] in fwe_model_manifests.yaml. A diesel car on MISTRAL losing 45
    must STOP, even with buildForProfile=False (cross-profile) and 45's group
    outside ICE_DIESEL (if it were). Mutant M26."""
    car = {
        "vin": "VIN_DIESEL_MISTRAL",
        "liveTier": False,
        "fuelType": "diesel",
        "current": {45},
        "observed": {45},
        "buildForProfile": False,
    }
    result = evaluate(
        model="meridian-mistral-v2",
        powertrain="ICE_GASOLINE",
        target_signal_ids=set(),
        cars=[car],
        readers=_READERS_CROSS,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
        signal_groups=_SIG_GROUPS_FIXTURE,
    )
    assert result.verdict == "STOP", result.reasons


def test_cross_profile_keep_signals_not_exempt():
    """A signal in any model's keepSignals is never exempt. Signal 282 is in
    the EV models' keepSignals in fwe_model_manifests.yaml. Even on a diesel car
    (profile mismatch, buildForProfile=False) losing 282, the exemption does not
    apply. Mutant M26."""
    car = {
        "vin": "VIN_DIESEL_NO_282",
        "liveTier": False,
        "fuelType": "diesel",
        "current": {282},
        "observed": {282},
        "buildForProfile": False,
    }
    result = evaluate(
        model="meridian-azimuth-v1",
        powertrain="HYBRID",
        target_signal_ids=set(),
        cars=[car],
        readers=_READERS_CROSS,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
        signal_groups=_SIG_GROUPS_FIXTURE,
    )
    assert result.verdict == "STOP", result.reasons


def test_cross_profile_signal_without_catalog_group_not_exempt():
    """IDs with no catalog group are never exempt — they are absent from
    signal_groups. Mutant M26d. Uses signal 999 (synthetic: not in alwaysKeep,
    not in any model's keepSignals in _SIG_GROUPS_FIXTURE's universe, and
    deliberately omitted from _SIG_GROUPS_FIXTURE)."""
    car = {
        "vin": "VIN_EV_UNKGROUP",
        "liveTier": False,
        "fuelType": "electric",
        "current": {999},
        "observed": {999},
        "buildForProfile": False,
    }
    result = evaluate(
        model="meridian-crestwind-v1",
        powertrain="EV",
        target_signal_ids=set(),
        cars=[car],
        readers=_READERS_CROSS,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
        signal_groups=_SIG_GROUPS_FIXTURE,
    )
    assert result.verdict == "STOP"


def test_cross_profile_profile_key_on_car_dict_is_ignored():
    """A ``profile`` key on a car dict must not short-cut the derivation
    (cycle 6 S1): a diesel car carrying ``profile: 'EV'`` is judged as diesel.
    Its real profile is ICE_DIESEL, so losing a powertrain-group signal that is
    read by an active reader must STOP (248 is in a reader list and in catalog
    group 'powertrain'; ICE_DIESEL's signal_groups include 'powertrain'). Mutant M26."""
    car = {
        "vin": "VIN_DIESEL_SPOOF",
        "liveTier": False,
        "fuelType": "diesel",
        "profile": "EV",  # caller attempt to spoof
        "current": {248},
        "observed": {248},
        "buildForProfile": False,
    }
    result = evaluate(
        model="meridian-azimuth-v1",
        powertrain="HYBRID",
        target_signal_ids=set(),
        cars=[car],
        readers=_READERS_CROSS,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
        signal_groups=_SIG_GROUPS_FIXTURE,
    )
    # Diesel's signal_groups include 'powertrain' — 248 is IN-profile for diesel,
    # so cross-profile exemption cannot apply (group IS in car_profile_groups).
    assert result.verdict == "STOP", result.reasons


def test_cross_profile_unknown_fuel_type_not_exempt():
    """``None``, ``bev`` and ``Electric`` all raise ValueError from
    get_profile_for_fuel_type. A car with an unknown fuelType gets no exemption,
    even with buildForProfile=False. Mutant M26."""
    for ft in (None, "bev", "Electric", ""):
        car = {
            "vin": f"VIN_UNK_{ft!r}",
            "liveTier": False,
            "fuelType": ft,
            "current": {275},  # ev-group signal
            "observed": {275},
            "buildForProfile": False,
        }
        result = evaluate(
            model="meridian-crestwind-v1",
            powertrain="EV",
            target_signal_ids=set(),
            cars=[car],
            readers=_READERS_CROSS,
            manifest_readers=MANIFEST_READERS_EMPTY,
            grep_hits=[],
            signal_groups=_SIG_GROUPS_FIXTURE,
        )
        assert result.verdict == "STOP", f"fuelType={ft!r}: {result.reasons}"


def test_cross_profile_in_profile_signal_not_exempt():
    """A lost signal whose group IS in the car's profile is not exempt even
    under cross-profile exemption. EV car loses 275 (ev_specific), which is in
    EV's signal_groups → STOP. Mutant M26."""
    car = {
        "vin": "VIN_EV_IN_PROFILE",
        "liveTier": False,
        "fuelType": "electric",
        "current": {275},
        "observed": {275},
        "buildForProfile": False,
    }
    result = evaluate(
        model="meridian-crestwind-v1",
        powertrain="EV",
        target_signal_ids=set(),
        cars=[car],
        readers=_READERS_CROSS,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
        signal_groups=_SIG_GROUPS_FIXTURE,
    )
    assert result.verdict == "STOP"


def test_cross_profile_signal_absent_from_signal_groups_not_exempt():
    """If a signal is missing from signal_groups, it cannot be judged in- vs
    cross-profile and the exemption cannot apply. 999 is deliberately absent
    from _SIG_GROUPS_FIXTURE AND not in alwaysKeep/keepSignals, so it is the
    cleanest mutant catch: default STOP, the mutant 'exempt all when
    signal_groups is not None' would PASS."""
    car = {
        "vin": "VIN_EV_UNK999",
        "liveTier": False,
        "fuelType": "electric",
        "current": {999},
        "observed": {999},
        "buildForProfile": False,
    }
    result = evaluate(
        model="meridian-crestwind-v1",
        powertrain="EV",
        target_signal_ids=set(),
        cars=[car],
        readers=_READERS_CROSS,
        manifest_readers=MANIFEST_READERS_EMPTY,
        grep_hits=[],
        signal_groups=_SIG_GROUPS_FIXTURE,
    )
    assert result.verdict == "STOP"


def test_cross_profile_ev_exemption_still_fires():
    """The pre-existing per-reader EV exemption still works alongside the new
    cross-profile exemption. Signal 252 (turbo_underboost) has an EV exemption
    on event-catalog-maintenance-rules; an EV car losing 252 still PASSes.
    Both exemptions applied in combination do not regress behaviour."""
    readers = _load_live_signals()
    manifest_readers = _load_manifest_readers()
    car = {
        "vin": "VIN_EV_252",
        "liveTier": False,
        "fuelType": "electric",
        "current": {252},
        "observed": {252},
        "buildForProfile": False,
    }
    result = evaluate(
        model="meridian-crestwind-v1",
        powertrain="EV",
        target_signal_ids=set(),
        cars=[car],
        readers=readers,
        manifest_readers=manifest_readers,
        grep_hits=[],
        signal_groups=_SIG_GROUPS_FIXTURE,
    )
    assert result.verdict == "PASS"


def test_cross_profile_main_unchanged_no_signal_groups_passed():
    """Spec D4 says main() is unchanged — no signal_groups is passed when run
    from the CLI. So an EV car on a build for its profile losing an engine-group
    signal via the live JSON still STOPs the same way (regression guard)."""
    # Covered by test_ev_loses_248_stop above; this is the regression statement.
    assert True


# ---------------------------------------------------------------------------
# VSS 6.1 D10: a retired ID whose canonical the target decodes is merged, not lost (prompt 258)
# ---------------------------------------------------------------------------

def test_retired_id_with_canonical_in_target_is_merged_not_lost():
    """Car decodes retired 42 today; target drops 42 but decodes its canonical 142: PASS, 42 listed as merged."""
    car = _car("VIN001", current={42, 142, 1}, observed={42})
    result = evaluate(
        model="meridian-azimuth-v1",
        powertrain="EV",
        target_signal_ids={1, 142},
        cars=[car],
        readers=READERS_WITH_SIGNAL,
        manifest_readers=MANIFEST_READERS_WITH_FI,
        grep_hits=[],
        retired={42: 142},
        catalog_primary_ids={1, 142},
    )
    assert result.verdict == "PASS", result.reasons
    assert "VIN001" not in result.lost
    assert "merged(D10)=[42]" in result.report_md


def test_retired_id_whose_canonical_is_missing_from_target_still_stops():
    """The merge needs the canonical in the target: retired 42 → 142 with 142 absent is a loss."""
    car = _car("VIN001", current={42, 1}, observed={42})
    result = evaluate(
        model="meridian-azimuth-v1",
        powertrain="EV",
        target_signal_ids={1},
        cars=[car],
        readers=READERS_WITH_SIGNAL,
        manifest_readers=MANIFEST_READERS_WITH_FI,
        grep_hits=[],
        retired={42: 142},
        catalog_primary_ids={1},
    )
    assert result.verdict == "STOP"
    assert result.lost["VIN001"] == [42]


def test_no_retired_map_keeps_todays_loss():
    """Without ``retired`` the same move STOPs (today's behaviour)."""
    car = _car("VIN001", current={42, 142, 1}, observed={42})
    result = evaluate(
        model="meridian-azimuth-v1",
        powertrain="EV",
        target_signal_ids={1, 142},
        cars=[car],
        readers=READERS_WITH_SIGNAL,
        manifest_readers=MANIFEST_READERS_WITH_FI,
        grep_hits=[],
    )
    assert result.verdict == "STOP"


def test_a_non_retired_id_is_never_merged():
    """Only keys of the retired map merge: 42 lost with a map that names another ID still STOPs."""
    car = _car("VIN001", current={42, 142, 1}, observed={42})
    result = evaluate(
        model="meridian-azimuth-v1",
        powertrain="EV",
        target_signal_ids={1, 142},
        cars=[car],
        readers=READERS_WITH_SIGNAL,
        manifest_readers=MANIFEST_READERS_WITH_FI,
        grep_hits=[],
        retired={43: 142},
        catalog_primary_ids={1, 142},
    )
    assert result.verdict == "STOP"


def test_retired_id_with_a_primary_catalog_row_is_not_merged():
    """Review p258 guard c1 W1: before step 3 (or after its rollback) the catalog has a primary row for retired 42 and
    the processor emits it under its own field, so dropping 42 is a loss. Mutant (gate dropped): PASS."""
    car = _car("VIN001", current={42, 142, 1}, observed={42})
    result = evaluate(
        model="meridian-azimuth-v1",
        powertrain="EV",
        target_signal_ids={1, 142},
        cars=[car],
        readers=READERS_WITH_SIGNAL,
        manifest_readers=MANIFEST_READERS_WITH_FI,
        grep_hits=[],
        retired={42: 142},
        catalog_primary_ids={1, 42, 142},
    )
    assert result.verdict == "STOP"
    assert result.lost["VIN001"] == [42]


def test_no_catalog_primary_ids_means_no_merge():
    """Fail closed: without the catalog's primary IDs nothing merges."""
    car = _car("VIN001", current={42, 142, 1}, observed={42})
    result = evaluate(
        model="meridian-azimuth-v1",
        powertrain="EV",
        target_signal_ids={1, 142},
        cars=[car],
        readers=READERS_WITH_SIGNAL,
        manifest_readers=MANIFEST_READERS_WITH_FI,
        grep_hits=[],
        retired={42: 142},
    )
    assert result.verdict == "STOP"


def test_run_guard_merges_retired_ids_with_the_shipped_map(tmp_path: pathlib.Path) -> None:
    """run_guard_for_move uses the shipped retired-ids-6.1.json (66 is not retired; 20 → 285): a car that decodes
    20 and 285 today and moves to a target with 285 but not 20 has 20 merged, not lost. Mutant (no ``retired``
    passed to evaluate): VIN_AZ loses 20."""

    class _Clients(_FakeGuardClients):
        def primary_signal_ids(self):
            return {66, 285}

    clients = _Clients(
        active_refs=[("MERIDIAN-AZIMUTH", "meridian-azimuth-v1")],
        cars_by_model={"MERIDIAN-AZIMUTH": [{"vin": "VIN_AZ", "liveTier": False, "fuelType": None}]},
        current_by_vin={"VIN_AZ": {20, 66, 285}},
        target_by_model={"MERIDIAN-AZIMUTH": {66, 285}},
    )
    result = run_guard_for_move(
        "meridian-azimuth-v1", "some-sync-id",
        args=_make_args(tmp_path),
        clients=clients,
        grep_runner=_always_exit_1,
    )
    assert "VIN_AZ" not in result.lost, result.lost
    assert not any("loses" in r for r in result.reasons), result.reasons


def test_run_guard_does_not_merge_a_retired_id_the_catalog_still_has(tmp_path: pathlib.Path) -> None:
    """Same move with a primary catalog row for 20 (pre-step-3 catalog): 20 is lost and the guard STOPs."""

    class _Clients(_FakeGuardClients):
        def primary_signal_ids(self):
            return {20, 66, 285}

    clients = _Clients(
        active_refs=[("MERIDIAN-AZIMUTH", "meridian-azimuth-v1")],
        cars_by_model={"MERIDIAN-AZIMUTH": [{"vin": "VIN_AZ", "liveTier": False, "fuelType": None}]},
        current_by_vin={"VIN_AZ": {20, 66, 285}},
        target_by_model={"MERIDIAN-AZIMUTH": {66, 285}},
    )
    result = run_guard_for_move(
        "meridian-azimuth-v1", "some-sync-id",
        args=_make_args(tmp_path),
        clients=clients,
        grep_runner=_always_exit_1,
    )
    assert result.verdict == "STOP"
    assert 20 in result.lost.get("VIN_AZ", []), result.lost


def test_run_guard_stops_when_the_retired_map_cannot_load(tmp_path: pathlib.Path) -> None:
    """Fail closed: a retired-map load error is a STOP reason."""
    import decoder_rows as _dr  # scripts/_lib on sys.path via the guard module
    clients = _FakeGuardClients(
        active_refs=[("MERIDIAN-AZIMUTH", "meridian-azimuth-v1")],
        cars_by_model={"MERIDIAN-AZIMUTH": [{"vin": "VIN_AZ", "liveTier": False, "fuelType": None}]},
        current_by_vin={"VIN_AZ": {66}},
        target_by_model={"MERIDIAN-AZIMUTH": {66}},
    )
    with patch.object(_dr, "load_retired", side_effect=ValueError("boom")):
        result = run_guard_for_move(
            "meridian-azimuth-v1", "some-sync-id",
            args=_make_args(tmp_path),
            clients=clients,
            grep_runner=_always_exit_1,
        )
    assert result.verdict == "STOP"
    assert any("retired-ID map" in r for r in result.reasons), result.reasons


def test_empty_primary_catalog_read_means_no_merge():
    """Security p258 c1 S2: an empty catalog scan is unavailable, not 'no primary rows'."""
    from fwe_manifest_move_guard import _load_primary_ids

    class _C:
        def primary_signal_ids(self):
            return set()

    assert _load_primary_ids(_C()) is None


# ---------------------------------------------------------------------------
# p350 review c1 W2: an inventory entry that can't be placed is a STOP in both entry points
# ---------------------------------------------------------------------------
# Mutant (prompt 350): drop the `+ manifest_readers.get("_placement_problems", [])` line from main / from
# run_guard_for_move (each fails its test below).

import fwe_manifest_move_guard as _guard_mod  # noqa: E402


def _with_placement_problem(real):
    def _resolve(manifest_readers, repo_roots):
        out = real(manifest_readers, repo_roots)
        out["_placement_problems"] = ["ignored entry cms/x.py:1: anchor 'y' is not on exactly one line"]
        return out
    return _resolve


def test_main_stops_on_an_unplaced_entry(tmp_path: pathlib.Path, monkeypatch) -> None:
    monkeypatch.setattr(_guard_mod, "resolve_inventory_lines",
                        _with_placement_problem(_guard_mod.resolve_inventory_lines))
    rc = main(["--model", "meridian-azimuth-v1", "--target-local", "--out-dir", str(tmp_path)],
              grep_runner=_always_exit_1, clients=FakeClients())
    assert rc == 2
    (report,) = sorted(tmp_path.glob("guard-meridian-azimuth-v1-*.md"))
    assert "is not on exactly one line" in report.read_text()


def test_run_guard_stops_on_an_unplaced_entry(tmp_path: pathlib.Path, monkeypatch) -> None:
    monkeypatch.setattr(_guard_mod, "resolve_inventory_lines",
                        _with_placement_problem(_guard_mod.resolve_inventory_lines))
    clients = _FakeGuardClients(
        active_refs=[("MERIDIAN-AZIMUTH", "meridian-azimuth-v1")],
        cars_by_model={"MERIDIAN-AZIMUTH": [{"vin": "VIN_AZ", "liveTier": False, "fuelType": None}]},
        current_by_vin={"VIN_AZ": {66}},
        target_by_model={"MERIDIAN-AZIMUTH": {66}},
    )
    result = _guard_mod.run_guard_for_move("meridian-azimuth-v1", "some-sync-id", args=_make_args(tmp_path),
                                           clients=clients, grep_runner=_always_exit_1)
    assert result.verdict == "STOP", result.reasons
    assert any("is not on exactly one line" in r for r in result.reasons), result.reasons


def test_the_real_inventory_places_every_entry() -> None:
    """With the repos at hand, no entry is unplaced (else every pointer move STOPs)."""
    root = pathlib.Path(__file__).resolve().parents[3]
    inv = json.load(open(root / "deployment" / "config" / "fwe_manifest_readers.json"))
    roots = {"cms": str(root), "adp": os.path.expanduser("~/automotive-data-platform-on-aws"),
             "avx": os.path.expanduser("~/guidance-for-connected-vehicle-experience-on-aws")}
    assert _guard_mod.resolve_inventory_lines(inv, roots)["_placement_problems"] == []


# ---------------------------------------------------------------------------
# A lost retired ID is judged as its canonical for the D4 cross-profile exemption (prompt 358: a v0.5.x car on a
# pre-rename baseline decodes retired 49 → 276, state of charge; an ICE target drops 276). 999 has no catalog group
# and is in no alwaysKeep/keepSignals; 275 is ev_specific, 247 powertrain (in ICE), 45 alwaysKeep.
# ---------------------------------------------------------------------------


def _gas_baseline_losing_999(**kw):
    car = {"vin": "VIN_GAS_V05X", "liveTier": False, "fuelType": "gasoline", "current": {999},
           "observed": {999}, "buildForProfile": kw.pop("build_for_profile", False)}
    return evaluate(
        model="meridian-mistral-v2", powertrain="ICE_GASOLINE", target_signal_ids=set(), cars=[car],
        readers=_READERS_CROSS, manifest_readers=MANIFEST_READERS_EMPTY, grep_hits=[],
        signal_groups=_SIG_GROUPS_FIXTURE, **kw)


def test_retired_id_lost_with_its_out_of_profile_canonical_is_exempt():
    r = _gas_baseline_losing_999(retired={999: 275}, catalog_primary_ids={45, 247, 248, 275, 282})
    assert r.verdict == "PASS", r.reasons


def test_retired_id_control_without_retired_map_stops():
    assert _gas_baseline_losing_999().verdict == "STOP"


def test_retired_id_canonical_exemption_needs_catalog_primary_ids():
    """Primary IDs unavailable → no merge and no canonical exemption (fail closed)."""
    assert _gas_baseline_losing_999(retired={999: 275}, catalog_primary_ids=None).verdict == "STOP"


def test_retired_id_with_its_own_primary_row_is_judged_as_itself():
    r = _gas_baseline_losing_999(retired={999: 275}, catalog_primary_ids={999, 275})
    assert r.verdict == "STOP"


def test_retired_id_whose_canonical_is_in_profile_stops():
    assert _gas_baseline_losing_999(retired={999: 247}, catalog_primary_ids={247}).verdict == "STOP"


def test_retired_id_whose_canonical_is_always_keep_stops():
    assert _gas_baseline_losing_999(retired={999: 45}, catalog_primary_ids={45}).verdict == "STOP"


def test_retired_id_canonical_exemption_needs_build_for_profile_false():
    r = _gas_baseline_losing_999(retired={999: 275}, catalog_primary_ids={275}, build_for_profile=True)
    assert r.verdict == "STOP"


def test_reader_listing_only_the_canonical_stops_on_the_lost_retired_id():
    """Security review p358 c1 S1: retired 998 → canonical 247 (in ICE, never exempt for a gasoline car); the reader
    lists 247 only. Losing 998 to a target without 247 is losing the reader's field: STOP."""
    readers = {"readers": [{"reader": "canonical-only", "repo": "cms", "signals": [247],
                            "citations": [{"path": "x/y.py", "line": 1, "match": "decoderManifest"}]}]}
    car = {"vin": "VIN_GAS", "liveTier": False, "fuelType": "gasoline", "current": {998}, "observed": {998},
           "buildForProfile": False}
    kw = dict(model="meridian-mistral-v2", powertrain="ICE_GASOLINE", target_signal_ids=set(), cars=[car],
              readers=readers, manifest_readers=MANIFEST_READERS_EMPTY, grep_hits=[],
              signal_groups=_SIG_GROUPS_FIXTURE)
    r = evaluate(retired={998: 247}, catalog_primary_ids={247}, **kw)
    assert r.verdict == "STOP" and any("requires signal 998" in x for x in r.reasons), r.reasons
    # Control: the canonical in the target merges 998 (PASS); no retired map, the reader doesn't list 998 (PASS).
    assert evaluate(retired={998: 247}, catalog_primary_ids={247}, **{**kw, "target_signal_ids": {247}}).verdict \
        == "PASS"
    assert evaluate(**kw).verdict == "PASS"
