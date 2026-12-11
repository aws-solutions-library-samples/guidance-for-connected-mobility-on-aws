"""Pins the AVX storage shape CMS's FI Action Queue reads (AVX contract § 7, § 8, § 10a).

CMS reads AVX's tables directly (AVX spec 2026-10-02-fi-action-queue-stage-a, D7), so
an AVX storage change can break CMS silently (spec R3). Nothing in AVX reads the
actions `by_fleet` index, so this file is its only reader-side pin (Group 3 review
Cycle 10 S5).

Two halves:
  * the literal half always runs and pins CMS's own constants;
  * the cross-repo half reads AVX's source (`vsa-tier2-stack.ts`, `action.schema.json`,
    `agents/executors/policy.py`, `agents/tier2/contract.py`) and checks CMS agrees.
    It needs the AVX repo: set ``AVX_REPO``, or keep it at
    ``~/guidance-for-connected-vehicle-experience-on-aws``. Without it the half skips,
    and the live test (`test_fi_action_queue_live.py`) still checks the real tables.

Run from ``modules/cms_ui/source/handlers/main_api/``::

    python3 -m pytest test_fi_action_queue_storage_pin.py -v
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fi_action_queue as q  # noqa: E402


def _avx_root() -> Path | None:
    for candidate in (os.environ.get("AVX_REPO"),
                      str(Path.home() / "guidance-for-connected-vehicle-experience-on-aws")):
        if candidate and (Path(candidate) / "infrastructure/lib/vsa-tier2-stack.ts").is_file():
            return Path(candidate)
    return None


AVX = _avx_root()
needs_avx = pytest.mark.skipif(AVX is None, reason="AVX repo not available (set AVX_REPO)")


# ── Literal half ────────────────────────────────────────────────────────────

def test_literal_index_and_key_names():
    assert (q.FINDINGS_BY_FLEET_INDEX, q.FINDINGS_BY_FLEET_PK) == ("by_fleet", "fleet_id")
    assert (q.ACTIONS_BY_FLEET_INDEX, q.ACTIONS_BY_FLEET_PK, q.ACTIONS_BY_FLEET_SK) == \
        ("by_fleet", "fleet_id", "updated_at")
    assert (q.RUNS_PK, q.RUNS_SK) == ("agent_component", "started_at")
    assert (q.RULES_PK, q.RULES_SK) == ("fleet_id", "rule_id")


def test_literal_agent_components():
    assert q.AGENTS["agent-2-vehicle-health"][1] == (
        ("battery", "daily"), ("tires", "daily"), ("brakes", "daily"), ("diagnostics", "frequent"))
    assert q.AGENTS["agent-fi-evaluator"][1] == (("evaluator", "event"),)
    assert q.AGENTS["agent-fi-cost"][1] == (("cost", "daily"),)
    assert q.AGENTS["agent-fi-recall-warranty"][1] == (("recall", "daily"), ("warranty", "daily"))
    assert q.AGENTS["agent-fi-rebalancing"][1] == (("rebalance", "daily"),)


# ── Cross-repo half ─────────────────────────────────────────────────────────

def _gsi_blocks(ts: str, table_var: str) -> list[str]:
    return re.findall(r"this\." + re.escape(table_var) + r"\.addGlobalSecondaryIndex\(\{(.*?)\}\);", ts, re.S)


def _gsi(ts: str, table_var: str, index: str) -> tuple[str, str | None]:
    for block in _gsi_blocks(ts, table_var):
        if re.search(r"indexName:\s*'" + re.escape(index) + "'", block):
            pk = re.search(r"partitionKey:\s*\{\s*name:\s*'([^']+)'", block).group(1)
            sk = re.search(r"sortKey:\s*\{\s*name:\s*'([^']+)'", block)
            return pk, sk.group(1) if sk else None
    raise AssertionError(f"{table_var} has no GSI {index}")


def _table_keys(ts: str, construct: str) -> tuple[str, str | None]:
    block = re.search(r"new dynamodb\.Table\(this, '" + construct + r"', \{(.*?)\}\);", ts, re.S).group(1)
    pk = re.search(r"partitionKey:\s*\{\s*name:\s*'([^']+)'", block).group(1)
    sk = re.search(r"sortKey:\s*\{\s*name:\s*'([^']+)'", block)
    return pk, sk.group(1) if sk else None


@needs_avx
def test_findings_by_fleet_matches_avx():
    ts = (AVX / "infrastructure/lib/vsa-tier2-stack.ts").read_text()
    assert _gsi(ts, "avxFindingsTable", q.FINDINGS_BY_FLEET_INDEX) == (q.FINDINGS_BY_FLEET_PK, None)


@needs_avx
def test_actions_by_fleet_matches_avx():
    ts = (AVX / "infrastructure/lib/vsa-tier2-stack.ts").read_text()
    assert _gsi(ts, "avxActionsTable", q.ACTIONS_BY_FLEET_INDEX) == (q.ACTIONS_BY_FLEET_PK, q.ACTIONS_BY_FLEET_SK)


@needs_avx
def test_runs_and_rules_keys_match_avx():
    ts = (AVX / "infrastructure/lib/vsa-tier2-stack.ts").read_text()
    assert _table_keys(ts, "AvxAgentRuns") == (q.RUNS_PK, q.RUNS_SK)
    assert _table_keys(ts, "AvxApprovalRules") == (q.RULES_PK, q.RULES_SK)


@needs_avx
def test_failure_reason_vocabulary_matches_the_schema():
    schema = json.loads((AVX / "agents/tier2/schemas/action.schema.json").read_text())
    pattern = schema["$defs"]["audit_entry"]["properties"]["failure_reason"]["pattern"]
    assert q.FAILURE_REASON_RE.pattern == pattern


def _avx_target_reason_modules():
    """AVX's `agents.executors.target_reason` and `.base`, or (None, None) before v2.8.

    Imported as packages with the AVX checkout on sys.path for this call only; both
    modules import only the standard library and each other.
    """
    if not (AVX / "agents/executors/target_reason.py").is_file():
        return None, None
    import importlib  # noqa: PLC0415
    saved_path = list(sys.path)
    saved_mods = {k: v for k, v in sys.modules.items() if k == "agents" or k.startswith("agents.")}
    for k in saved_mods:
        del sys.modules[k]
    sys.path.insert(0, str(AVX))
    try:
        tr = importlib.import_module("agents.executors.target_reason")
        base = importlib.import_module("agents.executors.base")
        return tr, base
    finally:
        sys.path[:] = saved_path
        for k in [k for k in sys.modules if k == "agents" or k.startswith("agents.")]:
            del sys.modules[k]
        sys.modules.update(saved_mods)


def _target_reason_samples():
    samples = [
        "Vehicle MRDVEH00000000021 is grounded and can't be moved.", "miles_term_expired",
        "  a\nb\tc  ", "a\u00a0b\u2028c", "<b>x</b>", "a > b", "",
        "x" * q.TARGET_REASON_MAX, "x" * (q.TARGET_REASON_MAX + 1),
        " " * 30 + "y" * q.TARGET_REASON_MAX, " " * q.TARGET_REASON_MAX_INPUT + "z",
        " " * (q.TARGET_REASON_MAX_INPUT - 1) + "z", None, 7, b"bytes",
    ]
    bmp = list(range(0, 0x3100)) + list(range(0xA000, 0xA100)) + list(range(0xD7F0, 0x10000))
    astral = (list(range(0x1F300, 0x1F700)) + list(range(0xE0000, 0xE0080))
              + [0x3FFFF, 0xF0000, 0xFFFFD, 0x100000, 0x10FFFF])
    return samples + [f"a{chr(cp)}b" for cp in bmp + astral]


@needs_avx
def test_target_reason_cleaning_matches_avx():
    """AVX contract § 10b: CMS shows a stored `target_reason` only when it is exactly
    AVX's cleaned form, so the two cleaners must agree character for character.

    Both run in this interpreter, so this pins the logic, not the Unicode database:
    CMS's Lambda (Python 3.9) and AVX's approve route (3.12) can disagree on a character
    newer than 3.9's Unicode version, and CMS then shows `failure_reason` (contract
    § 10b "Unicode versions").

    Skips (by name) only against an AVX checkout from before v2.8, which has neither the
    field nor the cleaner.
    """
    schema = json.loads((AVX / "agents/tier2/schemas/action.schema.json").read_text())
    prop = schema["$defs"]["audit_entry"]["properties"].get("target_reason")
    avx, _base = _avx_target_reason_modules()
    if prop is None and avx is None:
        pytest.skip("AVX checkout predates contract v2.8 (no target_reason): set AVX_REPO")
    assert prop is not None and avx is not None, "AVX has only half of target_reason"
    assert prop["maxLength"] == q.TARGET_REASON_MAX == avx.MAX_LEN
    assert q.TARGET_REASON_MAX_INPUT == avx.MAX_BODY_BYTES
    samples = _target_reason_samples()
    differ = [s for s in samples if q.clean_target_reason(s) != avx.clean_target_reason(s)]
    assert not differ, differ[:5]
    kept = [q.clean_target_reason(s) for s in samples]
    assert sum(k is not None for k in kept) > 10000  # anti-vacuity
    pattern = re.compile(prop["pattern"])
    assert all(pattern.match(k) for k in kept if k is not None)


@needs_avx
def test_target_reason_status_table_matches_avx():
    """CMS shows target text for exactly the targets and statuses AVX keeps it for."""
    avx, base = _avx_target_reason_modules()
    if avx is None:
        pytest.skip("AVX checkout predates contract v2.8 (no target_reason): set AVX_REPO")
    assert q.TARGET_REASON_STATUSES == avx.ALLOWED_STATUSES
    assert q.TARGET_REASON_NOT_REFUSALS == base.CLIENT_ERROR_4XX | base._NON_REFUSAL_4XX
    for target in list(avx.ALLOWED_STATUSES) + ["retail", "adp", "vehicle-command"]:
        for status in range(400, 500):
            avx_keeps = avx.kept_target_reason(target_system=target, failure_kind="target_refused",
                                               error_status=status, raw="x") == "x"
            cms_shows = q._shown_target_reason(
                {"to_status": "declined", "failure_kind": "target_refused",
                 "error_status": status, "target_reason": "x"}, target) == "x"
            assert avx_keeps == cms_shows, (target, status)


@needs_avx
def test_staleness_windows_match_the_alarms():
    ts = (AVX / "infrastructure/lib/vsa-tier2-stack.ts").read_text()
    block = re.search(r"runStalenessWindows[^=]*=\s*\[(.*?)\];", ts, re.S).group(1)
    assert "emptyHours: 27" in block
    assert re.search(r"component:\s*'diagnostics',\s*emptyHours:\s*2\b", block)
    assert q._STALE_AFTER["daily"].total_seconds() == 27 * 3600
    assert q._STALE_AFTER["frequent"].total_seconds() == 2 * 3600


@needs_avx
def test_cms_agent_components_match_avx():
    """Every CMS (agent, component) pair appears in AVX AGENT_ID_BY_COMPONENT, and vice versa.

    Parsed from AVX contract.py, not imported, so no cross-repo import chain.
    AVX added cost/recall/warranty/rebalance components (fb181eb8); the old
    test_health_components_and_agent_ids_match_avx that compared only the health
    agent against VALID_COMPONENTS went red then. This bidirectional check covers
    every agent CMS tracks.
    """
    contract_src = (AVX / "agents/tier2/contract.py").read_text()
    block = re.search(r"AGENT_ID_BY_COMPONENT[^=]*=\s*\{([^}]*)\}", contract_src, re.S).group(1)
    avx_map: dict[str, str] = {}
    for m in re.finditer(r'"([a-z_]+)":\s*"(agent-[a-z0-9-]+)"', block):
        avx_map[m.group(1)] = m.group(2)
    assert avx_map, "Could not parse AGENT_ID_BY_COMPONENT from AVX contract.py"

    # Guard: every CMS agent (except the evaluator, which has no finding component)
    # must be registered in AVX's map.  An agent-id rename on the AVX side — e.g.
    # "agent-fi-rebalance" instead of "agent-fi-rebalancing" — would pass the
    # per-component checks below while the rename went undetected.
    cms_non_evaluator = set(q.AGENTS) - {"agent-fi-evaluator"}
    avx_agent_ids = set(avx_map.values())
    missing_in_avx = cms_non_evaluator - avx_agent_ids
    assert not missing_in_avx, (
        f"CMS agents not registered in AVX AGENT_ID_BY_COMPONENT: {missing_in_avx}"
    )

    # Check 1: for every CMS (agent, component) pair where agent_id is a data-writing
    # agent (i.e., appears in AVX's map values), the component must be in AVX's map
    # and map back to the same agent.  The auto-approval evaluator's "evaluator"
    # component is not a finding-writing component and is absent from the map.
    avx_data_agents = set(avx_map.values())
    for agent_id, (_, components) in q.AGENTS.items():
        if agent_id not in avx_data_agents:
            continue
        for component, _ in components:
            avx_agent = avx_map.get(component)
            assert avx_agent == agent_id, (
                f"CMS ({agent_id!r}, {component!r}) but AVX maps {component!r} → {avx_agent!r}"
            )

    # Check 2: every AVX component whose agent CMS lists is also in CMS's AGENTS.
    cms_agent_ids = set(q.AGENTS.keys())
    for avx_component, avx_agent_id in avx_map.items():
        if avx_agent_id in cms_agent_ids:
            _, cms_components = q.AGENTS[avx_agent_id]
            cms_component_names = {c for c, _ in cms_components}
            assert avx_component in cms_component_names, (
                f"AVX ({avx_agent_id!r}, {avx_component!r}) not in CMS AGENTS[{avx_agent_id!r}] "
                f"= {cms_component_names}"
            )

    # Evaluator pin: the auto-approver writes run records under
    # "agent-fi-evaluator#evaluator".  Parse (not import) the handler to confirm
    # both strings appear together in the same write_run_record call.
    approver_src = (AVX / "lambdas/avx-auto-approver/handler.py").read_text()
    assert re.search(
        r'agent_id\s*=\s*"agent-fi-evaluator",\s*component\s*=\s*"evaluator"',
        approver_src, re.S,
    ), (
        "AVX auto-approver run-record: agent_id='agent-fi-evaluator' and "
        "component='evaluator' must appear together in the same write_run_record call"
    )


@needs_avx
def test_rule_kinds_match_the_policy_table():
    # AVX fb181eb8 (stage E G8) gave move_vehicles operator_required=True AND
    # auto_approvable=True with rule_limit_param="transfer_cost_usd".  CMS keeps
    # move_vehicles in NEVER_AUTO_APPROVED (no rule limit field on the rules screen
    # yet — backlog row "Rules screen move limit").
    spec = importlib.util.spec_from_file_location("_avx_policy", AVX / "agents/executors/policy.py")
    policy = importlib.util.module_from_spec(spec)
    sys.modules["_avx_policy"] = policy
    spec.loader.exec_module(policy)
    rows = policy.ACTION_KINDS

    # Auto-approvable: AVX has exactly one extra kind (move_vehicles) that CMS has
    # intentionally not yet added.  Any other extra on AVX's side is unexpected.
    avx_auto = {k for k, r in rows.items() if r.auto_approvable}
    assert avx_auto - set(q.AUTO_APPROVABLE_KINDS) == {"move_vehicles"}, (
        f"Expected only move_vehicles to be auto_approvable on AVX but absent from "
        f"CMS AUTO_APPROVABLE_KINDS; got {avx_auto - set(q.AUTO_APPROVABLE_KINDS)}"
    )
    assert set(q.AUTO_APPROVABLE_KINDS) - avx_auto == set(), (
        f"CMS AUTO_APPROVABLE_KINDS has kinds not in AVX auto_approvable: "
        f"{set(q.AUTO_APPROVABLE_KINDS) - avx_auto}"
    )

    # move_vehicles must still be operator_required with a rule_limit_param (G8-D6).
    mv = rows["move_vehicles"]
    assert mv.operator_required, "move_vehicles must still be operator_required on AVX"
    assert mv.rule_limit_param is not None, (
        "move_vehicles must have a rule_limit_param (G8-D6, bounds check)"
    )

    # Never-auto-approved set: CMS's never set must equal AVX's operator_required set
    # minus whatever CMS has now recognised as also auto_approvable (book_fleet_service,
    # stage E G8). move_vehicles is operator_required+auto_approvable on AVX but is not
    # yet in CMS's AUTO_APPROVABLE_KINDS, so it stays in NEVER_AUTO_APPROVED unchanged.
    never = {k for k, _, _ in q.NEVER_AUTO_APPROVED}
    assert never == {k for k, r in rows.items() if r.operator_required} - set(q.AUTO_APPROVABLE_KINDS)

    # Disjoint check: all never-kinds must not be auto_approvable, except move_vehicles
    # (the documented single exception whose allowance is pinned by the assertions above).
    assert all(not rows[k].auto_approvable for k in never if k != "move_vehicles"), (
        f"A kind other than move_vehicles is both operator_required and auto_approvable: "
        f"{[k for k in never if k != 'move_vehicles' and rows[k].auto_approvable]}"
    )

    # Guarded kinds: unchanged.
    guarded = {k: g for k, g, _ in q.NEVER_AUTO_APPROVED if g}
    assert guarded == {"exempt_recall": "G1", "ground_vehicle": "G2",
                       "submit_warranty_claim": "G3", "complete_recall": "G4"}

    # Order and no-duplicates on AUTO_APPROVABLE_KINDS: it is served as ruleableKinds to
    # the rules screen (fi_action_queue.py:1214), so order and uniqueness are observable.
    # Mutant (F1.2): add a duplicate → this fails.
    assert q.AUTO_APPROVABLE_KINDS == tuple(sorted(set(q.AUTO_APPROVABLE_KINDS))), (
        f"AUTO_APPROVABLE_KINDS must be sorted and contain no duplicates; "
        f"got {q.AUTO_APPROVABLE_KINDS!r}"
    )
