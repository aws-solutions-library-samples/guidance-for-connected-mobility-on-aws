"""No reader names a retired json_field (spec 2026-12-07-vss-6-1-signal-alignment T3.9, 3D.2c; decisions D-2, D-4, D-10).

D10 gave every signal ID one emitted field (``emit_json_field``); the ID's other ``json_field``s are retired names.
FWTelemetryProcessor writes only the emitted one, so a reader that names a retired one reads nothing on an FWE car.
This scans every git-tracked code file (``.py .java .ts .tsx .js .json .swift .sql .yaml .yml``) for each retired
name as a whole word. Both name sets are computed, never typed in:

- retired: for each signal ID in ``signal_catalog_seed.json`` with an ``emit_json_field``, every other ``json_field``
  on that ID's rows (the ``tire_fl..rr`` copies are not catalog names and are not scanned);
- raw-producer: the keys the MQTT simulators' payload builders send and every OEM manifest's ``cms_field``
  (``tests/_vss_producers.raw_producer_keys``, shared with ``test_flat_tire_rule_offline``). A retired name a
  producer still sends may be read anywhere (D-2), so it drops out of the scan by itself once the producer stops
  sending it.

Not scanned: ``.kiro/``, ``issues/``, ``docs/``, ``deployment/scripts/backups/``, Markdown/AsciiDoc (T3.6), and
comments, which read nothing. Comments are stripped per language and the rest of the line is scanned: Python
``#`` (by the tokenizer, so a ``#`` in a string and a line starting with ``*``/``**`` stay code);
Java/TS/JS/Swift ``//`` to end of line and ``/* ... */`` spans; SQL ``--`` and ``/* ... */``; YAML ``#`` after
whitespace. Quoted strings are kept in every language. JSON has no comments.

Allowed: the files in ``ALLOWED`` (each with its reason), and a line carrying ``HISTORY_MARKER`` on it or on the line
above: a reader of stored FWE history that keeps the retired name until T3.3's ``--rewrite-stores`` runs (D-4).
Every allowance must still be needed: an ``ALLOWED`` entry with no hit, or a marker that covers no hit, fails.
The ``HISTORY_MARKER = ...`` definition in this file is not a marker.
"""
from __future__ import annotations

import fnmatch
import io
import json
import re
import subprocess
import sys
import tokenize
from collections import defaultdict
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _vss_producers  # noqa: E402

_SCRIPTS = Path(__file__).resolve().parents[1]
_REPO = _SCRIPTS.parents[1]
_SELF = Path(__file__).resolve().relative_to(_REPO).as_posix()

_SIGNAL_SEED = _SCRIPTS / "signal_catalog_seed.json"

SCAN_SUFFIXES = (".py", ".java", ".ts", ".tsx", ".js", ".json", ".swift", ".sql", ".yaml", ".yml")
EXCLUDE_PREFIXES = (".kiro/", "issues/", "docs/", "deployment/scripts/backups/")
HISTORY_MARKER = "history until vss_rename --rewrite-stores (T3.3)"

# {path or fnmatch glob: reason}. Globs use fnmatch, where ``*`` also matches ``/``.
ALLOWED = {
    _SELF: "this scan: the allow-list reasons below name retired fields",
    # The catalog and its tooling.
    "deployment/scripts/signal_catalog_seed.json": "the catalog: its alias rows define the retired names",
    "deployment/scripts/patch_catalog_actuator_aliases.py": "writes the catalog's actuator alias rows",
    "deployment/config/fwe_live_reader_signals.json":
        "reader inventory: dated derivation notes and citations quoting AVX source (AVX not edited here)",
    # Producers (input names, not reads of processor output).
    "services/simulation/can_encoder.py": "producer: sim telemetry key -> DBC signal map (input names)",
    "services/simulation/realtime_telemetry_simulator.py": "producer: VehicleState.remote_start_active attribute",
    # Live captures and snapshots, byte-identical (D-10: tests map retired names to emitted ones at load time).
    "modules/cms_ui/source/handlers/main_api/tests/live_signals_fwe_MRDAZ01S0RC01ACSX.json":
        "live FWE liveSignals capture, byte-identical; test_vehicle_values maps its names at load (D-10)",
    "services/connectors/subscriptions/subscription_records/tests/fixtures/telemetry_row_live_tier_fwe.json":
        "live FWE telemetry row capture, byte-identical; test_flat_telemetry_delivery maps its names at load (D-10)",
    "services/simulation/tests/fixtures/safety_telemetry_live_2026-10-20.json":
        "live staging telemetry capture (2026-10-20), byte-identical: the names as sent before D10 (D-10)",
    "services/simulation/tests/fixtures/deployed_event_catalog_staging_2026_12_02.json":
        "snapshot of staging's deployed event catalog (2026-12-02): the rules as they were live, not a reader",
    # Catalog, seed, vss_rename and D2.x tests that name retired fields on purpose.
    "deployment/scripts/tests/test_flat_tire_rule_offline.py": "asserts the flat-tire rule watches no retired name",
    "deployment/scripts/tests/test_fwe_manifest_move_guard_clients.py": "catalog alias-row fixture (ID 305)",
    "deployment/scripts/tests/test_seed_event_catalog_no_models.py": "names the json_fields 3D.2c dropped from the seed",
    "deployment/scripts/tests/test_vss_catalog_seed.py": "catalog seed test: field owners of alias rows",
    "deployment/scripts/tests/test_vss_rename_*.py": "vss_rename apply/undo fixtures holding pre-rename rows",
    "modules/flink/src/test/java/com/cms/telemetry/FWTelemetryProcessorEmitFieldTest.java":
        "D2.2 test: alias rows must not be emitted",
    "modules/flink/src/test/java/com/cms/telemetry/SignalCatalog*Test.java":
        "catalog loader/alias tests: alias rows by name",
    # Reader tests: assert the retired name is ignored, or feed the capture's names (D-10) / stored history (D-4).
    "modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/__tests__/VehicleStatePanel.test.tsx":
        "asserts the retired remote_start_active is ignored",
    "modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/tabs/__tests__/OverviewTab.f25.test.tsx":
        "asserts retired tire names are not read",
    "modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/tabs/__tests__/CriticalEventsSection.test.tsx":
        "lowPressureWheel reads every wheel field shape a stored P2 alert can carry, the retired alias among them",
    "modules/flink/src/test/java/com/cms/telemetry/MaintenanceProcessorFlatTireMissingWheelTest.java":
        "feeds the tiresXXPressure alias frame the wheel alias set (EventCatalogEvaluator) still reads",
    "modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/__tests__/VehicleDTCsTable.sovd.test.tsx":
        "SOVD freeze-frame key intakeAirTemp, not a telemetry field",
    "modules/cms_ui/source/handlers/main_api/test_trip_energy.py": "tests the D-4 history fallback on stored rows",
    "modules/cms_ui/source/handlers/main_api/test_vehicle_values.py":
        "maps the FWE capture's names at load (D-10); tests retired names don't fill API keys",
    "services/connectors/subscriptions/subscription_records/tests/test_flat_telemetry_delivery.py":
        "maps the FWE capture's retired names to emitted ones at load (D-10)",
    "services/data_processing/lambda/dms_alert_publisher/test_handler.py": "docstring quoting a live alert row",
    "services/simulation/tests/test_catalog_driver_behavior_rules.py":
        "denylist of retired names and a capture-era rule",
    "services/simulation/tests/test_flat_tire_sim_followons.py": "docstring naming the retired tire field",
    # Simulator tests: VehicleState.remote_start_active, encoder input names, a local variable.
    "services/simulation/test_command_actuation.py": "producer test: VehicleState.remote_start_active",
    "services/simulation/tests/test_can_signals_and_start_values.py": "producer test: VehicleState.remote_start_active",
    "services/simulation/tests/test_presence_loop.py": "producer test: VehicleState.remote_start_active",
    "services/simulation/tests/test_body_ecu_responder.py":
        "producer test: VehicleState.remote_start_active (body-command responder, merged from main 0ac44937b)",
    "services/simulation/tests/test_sovd_local_socket.py":
        "SOVD freeze-frame key intakeAirTemp, not a telemetry field (merged from main 0ac44937b)",
    "services/simulation/tests/test_can_encoder_split.py": "producer test: can_encoder input names",
    "services/simulation/tests/test_scenario_believability.py": "local variable aeb_active over a scenario's frames",
    # Critical events (merged from main, prompt 185). The engine runs on today's catalog until the VSS units switch
    # converts its rules (vss_convert_critical_rules.py); these fixtures and tests model that pre-switch state.
    "modules/flink/src/test/resources/critical-events/replay-staging/*":
        "replay fixtures generated from today's staging FWE uploads (pre-switch field names, byte for byte)",
    "modules/flink/src/test/resources/critical-events/event-catalog-rows.json":
        "export of today's staging event-catalog rows (pre-switch)",
    "modules/flink/src/test/java/com/cms/telemetry/criticalevents/TestCatalog.java":
        "the engine tests' catalog: today's json_fields and alternate_json_fields per stage-1 input",
    "modules/flink/src/test/java/com/cms/telemetry/criticalevents/SeedRowsCmsUnitsTest.java":
        "today's staging catalog rows the seed rows are checked against before the switch",
    "modules/flink/src/test/java/com/cms/telemetry/criticalevents/VssUnitsTest.java":
        "replay-side conversion tests: old-name records in, VSS units out",
    "modules/flink/src/test/java/com/cms/telemetry/criticalevents/CriticalEventEvaluatorTest.java":
        "an FWE-path record with today's alternate field name resolves to its canonical input",
    "deployment/scripts/tests/test_high_engine_temp_units_offline.py":
        "names powertrainEngineCoolantTemp to assert the rule does NOT watch it",
    "deployment/scripts/tests/test_seed_signal_catalog_live_safe.py":
        "live-row fixtures copied from today's staging event catalog (pre-switch json_fields)",
}


def _catalog_rows() -> list[dict]:
    data = json.loads(_SIGNAL_SEED.read_text())
    return data if isinstance(data, list) else data.get("signals", data.get("items", []))


def _retired_json_fields() -> set[str]:
    """For each ID with an emit_json_field, its rows' other json_fields. IDs are int or str in the seed."""
    by_id: dict[str, list[dict]] = defaultdict(list)
    for row in _catalog_rows():
        by_id[str(row.get("signal_id"))].append(row)
    retired: set[str] = set()
    for rows in by_id.values():
        emitted = {r["emit_json_field"] for r in rows if r.get("emit_json_field")}
        if emitted:
            retired |= {r["json_field"] for r in rows if r.get("json_field") and r["json_field"] not in emitted}
    return retired


def _raw_producer_keys() -> set[str]:
    return _vss_producers.raw_producer_keys()


_NOT_LINE_BREAK = re.compile("[^\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")


def _blank(s: str) -> str:
    """Spaces for every character but line breaks (``str.splitlines``'s set), so line numbers and columns stay put."""
    return _NOT_LINE_BREAK.sub(" ", s)


def _strip_generic(text: str, line: tuple[str, ...], block: tuple[str, str] | None, quotes: str,
                   multiline_quotes: str = "", line_needs_space: bool = False) -> str:
    """Blank comments outside quoted strings. A ``'``/``"`` string ends at its quote or at end of line."""
    out: list[str] = []
    i, n, q = 0, len(text), None
    while i < n:
        c = text[i]
        if q:
            if c == "\\" and i + 1 < n:
                out.append(text[i:i + 2])
                i += 2
                continue
            if c == q or (c == "\n" and q not in multiline_quotes):
                q = None
            out.append(c)
            i += 1
            continue
        if block and text.startswith(block[0], i):
            j = text.find(block[1], i + len(block[0]))
            j = n if j < 0 else j + len(block[1])
            out.append(_blank(text[i:j]))
            i = j
            continue
        if any(text.startswith(m, i) for m in line) and (
                not line_needs_space or i == 0 or text[i - 1] in " \t\n"):
            j = text.find("\n", i)
            j = n if j < 0 else j
            out.append(_blank(text[i:j]))
            i = j
            continue
        if c in quotes:
            q = c
        out.append(c)
        i += 1
    return "".join(out)


def _strip_python(text: str) -> str:
    """Blank the tokenizer's COMMENT tokens; a file it can't tokenize falls back to a quote-aware ``#`` strip."""
    lines = text.split("\n")
    try:
        comments = [t for t in tokenize.generate_tokens(io.StringIO(text).readline) if t.type == tokenize.COMMENT]
    except (tokenize.TokenError, SyntaxError):
        return _strip_generic(text, ("#",), None, "'\"")
    for t in comments:
        (row, col), (_, end) = t.start, t.end
        lines[row - 1] = lines[row - 1][:col] + _blank(lines[row - 1][col:end]) + lines[row - 1][end:]
    return "\n".join(lines)


def _strip_comments(rel: str, text: str) -> str:
    if rel.endswith(".py"):
        return _strip_python(text)
    if rel.endswith((".java", ".ts", ".tsx", ".js", ".swift")):
        return _strip_generic(text, ("//",), ("/*", "*/"), "'\"`", multiline_quotes="`")
    if rel.endswith(".sql"):
        return _strip_generic(text, ("--",), ("/*", "*/"), "'\"")
    if rel.endswith((".yaml", ".yml")):
        return _strip_generic(text, ("#",), None, "'\"", line_needs_space=True)
    return text  # JSON: no comments


def _matches(rel: str, key: str) -> bool:
    return rel == key or fnmatch.fnmatchcase(rel, key)


def _allowed_by(rel: str) -> list[str]:
    return [k for k in ALLOWED if _matches(rel, k)]


def _scanned(rel: str) -> bool:
    if not rel.endswith(SCAN_SUFFIXES) or rel.startswith(EXCLUDE_PREFIXES):
        return False
    return "/docs/" not in f"/{rel}" and "/backups/" not in f"/{rel}"


@pytest.fixture(scope="module")
def scan():
    """(names, hits, marked): hits are (path, line, name) per occurrence; marked is the subset covered by a marker,
    with the marker's own (path, line)."""
    names = sorted(_retired_json_fields() - _raw_producer_keys())
    rx = re.compile(r"(?<![A-Za-z0-9_])(" + "|".join(map(re.escape, names)) + r")(?![A-Za-z0-9_])")
    tracked = subprocess.run(["git", "-C", str(_REPO), "ls-files", "-z"], capture_output=True, check=True)
    hits: list[tuple[str, int, str]] = []
    marked: dict[tuple[str, int, str], tuple[str, int]] = {}
    for rel in (p.decode("utf-8", errors="replace") for p in tracked.stdout.split(b"\x00") if p):
        if not _scanned(rel):
            continue
        try:
            text = (_REPO / rel).read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        lines = text.splitlines()
        code = _strip_comments(rel, text).splitlines()
        assert len(code) == len(lines), f"{rel}: comment strip changed the line count"
        for n, line in enumerate(code, start=1):
            for m in rx.finditer(line):
                hit = (rel, n, m.group(1))
                hits.append(hit)
                if HISTORY_MARKER in lines[n - 1]:
                    marked[hit] = (rel, n)
                elif n > 1 and HISTORY_MARKER in lines[n - 2]:
                    marked[hit] = (rel, n - 1)
    return names, hits, marked


def test_retired_and_raw_names_are_computed():
    """68 retired catalog names today (the inventory's 72 less the four tire_fl..rr copies); a retired name a
    producer sends is exempt, one it doesn't is scanned. Mutant: str() dropped from the signal_id grouping → 67."""
    retired, raw = _retired_json_fields(), _raw_producer_keys()
    assert len(retired) == 68, len(retired)
    assert not retired & {"tire_fl", "tire_fr", "tire_rl", "tire_rr"}
    assert {"soc", "volt", "trunk_locked"} <= retired & raw
    assert {"tiresFLPressure", "powertrainOdometer", "powertrainEVStateOfCharge", "engine_misfire_count"} <= (
        retired - raw)


def test_no_retired_json_field_outside_the_allowed_places(scan):
    _, hits, marked = scan
    bad = [f"{rel}:{n}: {name}" for rel, n, name in hits
           if not _allowed_by(rel) and (rel, n, name) not in marked]
    assert not bad, f"{len(bad)} retired json_field read(s) (read the emitted field; D-2/D-4): " + "; ".join(bad)


def test_each_allowance_still_matches_a_hit(scan):
    """An entry with no hit fails, so the list can't outlive its reason (mutant: an entry matching nothing → caught)."""
    _, hits, _ = scan
    used = {k for rel, _, _ in hits for k in _allowed_by(rel)}
    assert set(ALLOWED) - used == set(), f"allowances with no hit (drop them): {sorted(set(ALLOWED) - used)}"


def test_each_history_marker_covers_a_hit(scan):
    """A marker outside an allowed file that covers no retired name is stale (T3.3 or a move dropped the read)."""
    _, _, marked = scan
    covering = set(marked.values())
    out = subprocess.run(["git", "-C", str(_REPO), "grep", "-n", "-F", HISTORY_MARKER, "--", "."],
                         capture_output=True, text=True)
    assert out.returncode in (0, 1), out.stderr
    stale = []
    for entry in out.stdout.splitlines():
        rel, n, text = entry.split(":", 2)
        if rel == _SELF and text.lstrip().startswith("HISTORY_MARKER ="):
            continue  # the marker's definition, not a marker
        if _scanned(rel) and not _allowed_by(rel) and (rel, int(n)) not in covering:
            stale.append(f"{rel}:{n}")
    assert not stale, f"history markers covering no retired name: {stale}"
