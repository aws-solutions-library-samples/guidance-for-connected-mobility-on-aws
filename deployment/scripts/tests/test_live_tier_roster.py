# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Red tests for deployment/scripts/live_tier_roster.py — task 6.1.

Spec: ``.kiro/specs/2026-10-04-cms-adp-convergence-stage2/`` D10 and task 6.1.

These tests pin the D10 invariants for the live-tier roster script that will be
written in Group 6.  They are marked ``xfail(strict=True)`` because the module
does not yet exist; they become ordinary passing tests when the implementation
lands and the ``xfail`` decorator is removed.

A missing module surfaces as an AssertionError naming the task — not an import
error that aborts collection — so every test in this file fails with a clear
message rather than preventing the rest of the suite from running.

Properties asserted (one test per invariant, per D10 and task 6.1):
  D10-1  ``--apply`` without ``--account-id`` is refused (sys.exit(2)); the test
         also asserts that no DynamoDB write was attempted before the refusal.
  D10-2  ``--apply --account-id X`` with STS returning a different Account is
         refused (sys.exit(2)), naming the wrong account; no write attempted.
  D10-3  ``--apply`` with a stage other than ``staging`` is refused (sys.exit(2));
         no write attempted.
  D10-4a Opening a ``live`` (source) interval that overlaps an existing open
         interval for the same vehicle is refused.
  D10-4b check_interval_overlap returns False (no overlap) for intervals that do
         not overlap — the negative case; catches an always-True implementation.
  D10-5  Removing a vehicle from the roster writes a closing depot session.
  D10-6  Removing a vehicle retires its certificate, and the session close comes
         before the certificate retire in the action list.
  D10-7  The roster ranking is a pure function of (vehicleId, "live-tier-v1")
         so the 25-vehicle set is a subset of the 50-vehicle set; verified for
         both sorted and shuffled input lists.

``live`` is a source, not a kind (D4) — the overlap tests use ``source: 'live'``
and a real kind such as ``'driving'``.

Run from ``~/connected-mobility-guidance-on-aws/``::

    .venv/bin/python \\
        -m pytest deployment/scripts/tests/test_live_tier_roster.py -q \\
        -p no:cacheprovider
    # shows N xfailed

    .venv/bin/python \\
        -m pytest deployment/scripts/tests/test_live_tier_roster.py -q \\
        --runxfail -p no:cacheprovider
    # shows each test failing with an AssertionError naming the task
"""

from __future__ import annotations

import os
import random
import sys
from contextlib import redirect_stderr
from io import StringIO
from unittest.mock import MagicMock, call

import pytest


def _minted_result(vehicle_id):
    """The key-delivery writer's success result (vehicle_cert_provision RESULT_FIELDS).

    The roster records its certificateId as the evidence for retiring the certificate
    later (review c4 C1), so every provision stub returns the real shape."""
    return {'vehicleId': vehicle_id, 'hasCertificate': True,
            'certificateId': f'cid-{vehicle_id}', 'modelManifestAssigned': None}

_TASK = 'cms-adp-convergence-stage2 task 6.1'

# ── Module guard ──────────────────────────────────────────────────────────────
_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

try:
    import live_tier_roster as _mod
    _MISSING: str | None = None
except ImportError:
    _mod = None  # type: ignore[assignment]
    _MISSING = (
        "live_tier_roster not found — "
        + _TASK
        + "; module will be created in Group 6"
    )


# ── Env isolation ─────────────────────────────────────────────────────────────
@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    """Strip real AWS credentials; set unreachable dummy endpoint per test."""
    for key in list(os.environ):
        if key.startswith('AWS_'):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'testing')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'testing')
    monkeypatch.setenv('AWS_ENDPOINT_URL', 'http://127.0.0.1:1')
    monkeypatch.setenv('DEPLOYMENT_STAGE', 'staging')


# ── Helpers ───────────────────────────────────────────────────────────────────

def _require_mod():
    assert _mod is not None, _MISSING


_REAL_ACCT = '111111111111'
_STAGE = 'staging'


def _sts_returning(account: str) -> MagicMock:
    sts = MagicMock()
    sts.get_caller_identity.return_value = {
        'Account': account,
        'Arn': f'arn:aws:iam::{account}:role/test-role',
        'UserId': 'AIDXXXXXXXXXXXXXXX',
    }
    return sts


def _ddb_mock_tracking_writes() -> MagicMock:
    """Return a DynamoDB mock whose put_item / update_item / delete_item calls
    are tracked so the test can assert that no write happened before a refusal.
    """
    ddb = MagicMock()
    ddb.put_item.return_value = {}
    ddb.update_item.return_value = {}
    ddb.delete_item.return_value = {}
    return ddb


# ── D10-1: --apply without --account-id is refused ───────────────────────────

def test_apply_requires_account_id(monkeypatch):
    """``--apply`` without ``--account-id`` must exit 2 with a REFUSED message
    and must make no mutating DynamoDB call before the refusal.

    Task 6.1 D10 / Roster suggestion: refusal tests must assert no write happened.
    """
    _require_mod()
    parse_args = getattr(_mod, 'parse_args', None)
    assert parse_args is not None, (
        "live_tier_roster must expose parse_args() — " + _TASK
    )

    ddb = _ddb_mock_tracking_writes()
    boto3_mock = MagicMock()
    boto3_mock.client.return_value = ddb
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)

    with pytest.raises(SystemExit) as exc_info:
        with redirect_stderr(StringIO()):
            parse_args(['--apply', '--stage', _STAGE])
    assert exc_info.value.code == 2, (
        "--apply without --account-id must exit 2 — " + _TASK
    )
    # No write must have been attempted before the refusal
    assert ddb.put_item.call_count == 0, (
        "no DynamoDB write must occur before --account-id refusal — " + _TASK
    )
    assert ddb.update_item.call_count == 0, (
        "no DynamoDB update must occur before --account-id refusal — " + _TASK
    )


# ── D10-2: --account-id must match STS ───────────────────────────────────────

def test_apply_account_id_must_match_sts(monkeypatch):
    """``--apply --account-id X`` with STS returning a different Account must
    exit 2 with a REFUSED message naming the wrong account; no write before refusal.

    Task 6.1 D10 / Roster suggestion: refusal tests must assert no write happened.
    """
    _require_mod()
    run_fn = getattr(_mod, 'run', None) or getattr(_mod, 'main', None)
    assert run_fn is not None, (
        "live_tier_roster must expose run() or main() — " + _TASK
    )

    wrong_acct = '987654321098'
    ddb = _ddb_mock_tracking_writes()

    def _client(service, **kwargs):
        if service == 'sts':
            return _sts_returning(_REAL_ACCT)
        return ddb

    boto3_mock = MagicMock()
    boto3_mock.client.side_effect = _client
    # The refusal comes before any session (security review c1: with the check
    # removed, the MagicMock session's paged reads never ended and the run hung).
    boto3_mock.Session.side_effect = lambda *a, **kw: pytest.fail(
        'a session was created after the account mismatch')
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)

    with pytest.raises(SystemExit) as exc_info:
        with redirect_stderr(StringIO()) as err:
            run_fn(['--apply', '--stage', _STAGE, '--account-id', wrong_acct])
    assert exc_info.value.code == 2, (
        "--apply with wrong --account-id must exit 2 — " + _TASK
    )
    error_text = err.getvalue()
    assert wrong_acct in error_text or 'REFUSED' in error_text.upper(), (
        "REFUSED message must name the mismatching account — " + _TASK
    )
    assert ddb.put_item.call_count == 0, (
        "no DynamoDB write must occur before STS mismatch refusal — " + _TASK
    )


# ── D10-3: stage other than staging is refused ────────────────────────────────

def test_apply_refuses_non_staging_stage(monkeypatch):
    """``--apply`` with a stage other than ``staging`` must exit 2; no write
    before the refusal.

    Task 6.1 D10 / Roster suggestion: refusal tests must assert no write happened.
    """
    _require_mod()
    run_fn = getattr(_mod, 'run', None) or getattr(_mod, 'main', None)
    assert run_fn is not None, (
        "live_tier_roster must expose run() or main() — " + _TASK
    )

    ddb = _ddb_mock_tracking_writes()

    def _client(service, **kwargs):
        if service == 'sts':
            return _sts_returning(_REAL_ACCT)
        return ddb

    boto3_mock = MagicMock()
    boto3_mock.client.side_effect = _client
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)

    with pytest.raises(SystemExit) as exc_info:
        with redirect_stderr(StringIO()) as err:
            run_fn(['--apply', '--stage', 'prod', '--account-id', _REAL_ACCT])
    assert exc_info.value.code == 2, (
        "--apply with stage='prod' must exit 2 — " + _TASK
    )
    error_text = err.getvalue()
    assert 'prod' in error_text or 'REFUSED' in error_text.upper(), (
        "REFUSED message must name the disallowed stage — " + _TASK
    )
    assert ddb.put_item.call_count == 0, (
        "no DynamoDB write must occur before prod-stage refusal — " + _TASK
    )


# ── D10-4a: overlapping live interval is refused ─────────────────────────────

def test_overlap_live_interval_refused():
    """Opening a ``live`` (source) interval that overlaps an open existing
    interval of the same kind must be refused.

    Task 6.1 D10 / Roster suggestion: ``live`` is a source, not a kind (D4).
    The fixture uses ``source: 'live'`` and ``kind: 'driving'``.
    """
    _require_mod()
    check_overlap = getattr(_mod, 'check_interval_overlap', None)
    assert check_overlap is not None, (
        "live_tier_roster must expose check_interval_overlap() — " + _TASK
    )
    existing = [
        {
            'vehicleId': 'MRDN0000000000001',
            'source': 'live',
            'kind': 'driving',
            'fromDate': '2026-10-01',
            'untilDate': None,  # open interval
        },
    ]
    proposed = {
        'vehicleId': 'MRDN0000000000001',
        'source': 'live',
        'kind': 'driving',
        'fromDate': '2026-10-05',
    }
    result = check_overlap(existing=existing, proposed=proposed)
    assert result is True or (isinstance(result, str) and result), (
        "check_interval_overlap must return True (or an error string) for an "
        "overlap with an open live interval — " + _TASK
    )


# ── D10-4b: no overlap → check_interval_overlap returns False ────────────────

def test_check_interval_overlap_no_overlap():
    """check_interval_overlap must return False when the proposed interval does
    not overlap any existing interval.

    Task 6.1 D10 / Roster suggestion: the original test had no negative case —
    an always-True implementation would pass.

    Mutation that must be caught:
    - ``check_interval_overlap = lambda **kw: True`` always returns True;
      this test fails, detecting the mutation.
    """
    _require_mod()
    check_overlap = getattr(_mod, 'check_interval_overlap', None)
    assert check_overlap is not None, (
        "live_tier_roster must expose check_interval_overlap() — " + _TASK
    )

    # Closed interval that ended before the proposed interval starts — no overlap.
    existing_closed = [
        {
            'vehicleId': 'MRDN0000000000002',
            'source': 'backfill',
            'kind': 'driving',
            'fromDate': '2026-09-01',
            'untilDate': '2026-09-30',  # closed: ends before proposed
        },
    ]
    proposed_after = {
        'vehicleId': 'MRDN0000000000002',
        'source': 'live',
        'kind': 'driving',
        'fromDate': '2026-10-05',  # starts after existing closes
    }
    result = check_overlap(existing=existing_closed, proposed=proposed_after)
    assert result is False or result is None or (isinstance(result, str) and not result), (
        "check_interval_overlap must return False (or empty/None) when intervals "
        "do not overlap — " + _TASK
    )

    # Empty existing list — no overlap by definition.
    result_empty = check_overlap(existing=[], proposed=proposed_after)
    assert (
        result_empty is False
        or result_empty is None
        or (isinstance(result_empty, str) and not result_empty)
    ), (
        "check_interval_overlap must return False for an empty existing list — " + _TASK
    )


# ── D10-5 + D10-6: remove writes session close BEFORE certificate retire ──────

def test_remove_vehicle_closes_session_before_retiring_certificate():
    """Removing a vehicle from the roster must write the closing depot session
    before retiring its certificate.

    Task 6.1 D10 / Roster suggestion: the original tests for D10-5 and D10-6
    each checked presence but not order.  D10 requires close-session-before-retire.
    """
    _require_mod()
    build_removal = getattr(_mod, 'build_removal_actions', None)
    assert build_removal is not None, (
        "live_tier_roster must expose build_removal_actions() — " + _TASK
    )
    vehicle = {'vehicleId': 'MRDN0000000000050', 'fleetId': 'fleet-depot'}
    actions = build_removal(vehicle=vehicle)
    assert actions, (
        "build_removal_actions must return at least one action — " + _TASK
    )

    kinds = [a.get('kind') for a in actions]

    # Both must be present
    session_kinds = {'closing_depot_session', 'interval_close'}
    cert_kinds = {'retire_certificate', 'certificate_retire'}

    has_session = bool(session_kinds & set(kinds))
    has_cert = bool(cert_kinds & set(kinds))
    assert has_session, (
        f"removal actions must include a closing depot session write; got {kinds!r} — "
        + _TASK
    )
    assert has_cert, (
        f"removal actions must include a certificate-retirement step; got {kinds!r} — "
        + _TASK
    )

    # Session close must come before certificate retire in the action list
    session_idx = next(i for i, a in enumerate(actions) if a.get('kind') in session_kinds)
    cert_idx = next(i for i, a in enumerate(actions) if a.get('kind') in cert_kinds)
    assert session_idx < cert_idx, (
        f"closing depot session (position {session_idx}) must precede certificate "
        f"retire (position {cert_idx}) — " + _TASK
    )


# ── Kept for completeness: individual presence checks ────────────────────────

def test_remove_vehicle_writes_closing_depot_session():
    """Removing a vehicle from the roster must write a closing depot session.

    Task 6.1 D10: removing a vehicle writes the closing depot session.
    """
    _require_mod()
    build_removal = getattr(_mod, 'build_removal_actions', None)
    assert build_removal is not None, (
        "live_tier_roster must expose build_removal_actions() — " + _TASK
    )
    vehicle = {'vehicleId': 'MRDN0000000000050', 'fleetId': 'fleet-depot'}
    actions = build_removal(vehicle=vehicle)
    assert actions, "build_removal_actions must return at least one action — " + _TASK
    kinds = [a.get('kind') for a in actions]
    assert 'closing_depot_session' in kinds or 'interval_close' in kinds, (
        "removal actions must include a closing depot session write — " + _TASK
    )


def test_remove_vehicle_retires_certificate():
    """Removing a vehicle from the roster must mark its certificate as retired.

    Task 6.1 D10: removing a vehicle retires its certificate.
    """
    _require_mod()
    build_removal = getattr(_mod, 'build_removal_actions', None)
    assert build_removal is not None, (
        "live_tier_roster must expose build_removal_actions() — " + _TASK
    )
    vehicle = {'vehicleId': 'MRDN0000000000060', 'fleetId': 'fleet-depot'}
    actions = build_removal(vehicle=vehicle)
    assert actions, "build_removal_actions must return at least one action — " + _TASK
    kinds = [a.get('kind') for a in actions]
    assert 'retire_certificate' in kinds or 'certificate_retire' in kinds, (
        "removal actions must include a certificate-retirement step — " + _TASK
    )


# ── D10-7: ranking containment (25 ⊂ 50 ⊂ 100) with shuffled input ───────────

def test_ranking_containment_25_in_50_in_100():
    """The roster ranking must be a pure function of (vehicleId, "live-tier-v1")
    so the top-25 set is always a subset of the top-50, which is always a
    subset of the top-100.

    Task 6.1 D10 / Roster suggestion: the original test never shuffled its
    input, so a sort-stable implementation could pass by accident.  This test
    runs rank_vehicles on both the natural order and a randomly shuffled order
    and asserts the same sets are produced.
    """
    _require_mod()
    rank_fn = getattr(_mod, 'rank_vehicles', None)
    assert rank_fn is not None, (
        "live_tier_roster must expose rank_vehicles(vehicles, seed_key, n) — " + _TASK
    )

    vehicles = [{'vehicleId': f'MRDN{i:013d}'} for i in range(1, 201)]
    seed_key = 'live-tier-v1'

    top_25 = rank_fn(vehicles=vehicles, seed_key=seed_key, n=25)
    top_50 = rank_fn(vehicles=vehicles, seed_key=seed_key, n=50)
    top_100 = rank_fn(vehicles=vehicles, seed_key=seed_key, n=100)

    ids_25 = {v['vehicleId'] for v in top_25}
    ids_50 = {v['vehicleId'] for v in top_50}
    ids_100 = {v['vehicleId'] for v in top_100}

    assert len(ids_25) == 25, f"rank_vehicles(n=25) must return 25 vehicles — {_TASK}"
    assert len(ids_50) == 50, f"rank_vehicles(n=50) must return 50 vehicles — {_TASK}"
    assert len(ids_100) == 100, f"rank_vehicles(n=100) must return 100 vehicles — {_TASK}"

    assert ids_25 <= ids_50, (
        "top-25 must be a subset of top-50 (deterministic pure function) — " + _TASK
    )
    assert ids_50 <= ids_100, (
        "top-50 must be a subset of top-100 (deterministic pure function) — " + _TASK
    )

    # Shuffle the input and verify the same sets are produced — the ranking must
    # not depend on input order.
    rng = random.Random(42)
    shuffled = list(vehicles)
    rng.shuffle(shuffled)

    top_50_shuffled = rank_fn(vehicles=shuffled, seed_key=seed_key, n=50)
    ids_50_shuffled = {v['vehicleId'] for v in top_50_shuffled}
    assert ids_50_shuffled == ids_50, (
        "rank_vehicles must produce the same set regardless of input order "
        "(pure function of vehicleId + seed_key) — " + _TASK
    )

    # Idempotency: same inputs → same outputs
    top_50_again = rank_fn(vehicles=vehicles, seed_key=seed_key, n=50)
    assert {v['vehicleId'] for v in top_50_again} == ids_50, (
        "rank_vehicles must be deterministic for the same inputs — " + _TASK
    )



# ── New tests added by task 6.1 implementation ───────────────────────────────

def test_size_split_sums_to_size():
    """Each SIZE_SPLIT entry's fleet counts must sum to its key."""
    _require_mod()
    for size, splits in _mod.SIZE_SPLIT.items():
        total = sum(splits.values())
        assert total == size, (
            f"SIZE_SPLIT[{size}] sums to {total}, expected {size}"
        )


def test_ranking_with_booked_share_orders_by_share_then_sha():
    """With booked_share, higher share ranks first; sha256 breaks ties deterministically
    regardless of input order.
    """
    _require_mod()
    # Three rental vehicles with distinct booked_share values; shuffle input.
    vehicles = [
        {'vehicleId': 'MRDN-LOC-A-001', 'locationId': 'loc-A'},
        {'vehicleId': 'MRDN-LOC-B-001', 'locationId': 'loc-B'},
        {'vehicleId': 'MRDN-LOC-C-001', 'locationId': 'loc-C'},
    ]
    booked_share = {'loc-A': 0.8, 'loc-B': 0.5, 'loc-C': 0.1}
    rng = random.Random(7)
    for _ in range(5):
        shuffled = list(vehicles)
        rng.shuffle(shuffled)
        top2 = _mod.rank_vehicles(shuffled, n=2, booked_share=booked_share)
        ids = [v['vehicleId'] for v in top2]
        # loc-A (0.8) must be rank 1, loc-B (0.5) must be rank 2
        assert ids[0] == 'MRDN-LOC-A-001', f"highest share must rank first; got {ids}"
        assert ids[1] == 'MRDN-LOC-B-001', f"second share must rank second; got {ids}"


def test_fwe_provisioned_vehicles_rank_first():
    """fweProvisioned=True vehicles must sort before fweProvisioned=False regardless of sha."""
    _require_mod()
    vehicles = [
        {'vehicleId': f'MRDN-NON-{i:03d}', 'fweProvisioned': False}
        for i in range(10)
    ] + [
        {'vehicleId': f'MRDN-FWE-{i:03d}', 'fweProvisioned': True}
        for i in range(5)
    ]
    rng = random.Random(13)
    shuffled = list(vehicles)
    rng.shuffle(shuffled)
    top5 = _mod.rank_vehicles(shuffled, n=5)
    ids = {v['vehicleId'] for v in top5}
    fwe_ids = {f'MRDN-FWE-{i:03d}' for i in range(5)}
    assert ids == fwe_ids, f"all 5 FWE vehicles must rank in top-5; got {ids}"


def test_build_removal_non_minted_has_no_retire_or_secret():
    """minted_by_roster=False must omit retire_certificate and schedule_secret_deletion."""
    _require_mod()
    vehicle = {'vehicleId': 'MRDN-FWE-999', 'fleetId': 'fleet-depot'}
    actions = _mod.build_removal_actions(vehicle=vehicle, minted_by_roster=False)
    kinds = [a.get('kind') for a in actions]
    assert 'retire_certificate' not in kinds, (
        f"non-minted vehicle must not get retire_certificate; got {kinds}"
    )
    assert 'schedule_secret_deletion' not in kinds, (
        f"non-minted vehicle must not get schedule_secret_deletion; got {kinds}"
    )
    # Session close and roster delete must still be present
    assert any(k in kinds for k in ('closing_depot_session', 'interval_close')), (
        f"session close must still be present; got {kinds}"
    )
    assert 'roster_entry_delete' in kinds, (
        f"roster_entry_delete must still be present; got {kinds}"
    )


def test_check_interval_overlap_until_date_is_exclusive():
    """untilDate is exclusive: an interval ending on day X does not overlap one starting on X."""
    _require_mod()
    check_overlap = _mod.check_interval_overlap
    existing = [{
        'vehicleId': 'MRDN-EX-001', 'source': 'live', 'kind': 'driving',
        'fromDate': '2026-09-01', 'untilDate': '2026-10-01',
    }]
    # Proposed starts exactly on untilDate — must NOT overlap
    proposed_starts_on_until = {
        'vehicleId': 'MRDN-EX-001', 'source': 'live', 'kind': 'driving',
        'fromDate': '2026-10-01',
    }
    result = check_overlap(existing=existing, proposed=proposed_starts_on_until)
    assert result is False or result is None or (isinstance(result, str) and not result), (
        "proposed starting on existing untilDate must not overlap (exclusive bound)"
    )
    # Proposed starts one day before untilDate — MUST overlap
    proposed_overlaps = {
        'vehicleId': 'MRDN-EX-001', 'source': 'live', 'kind': 'driving',
        'fromDate': '2026-09-30',
    }
    result2 = check_overlap(existing=existing, proposed=proposed_overlaps)
    assert result2 is True or (isinstance(result2, str) and result2), (
        "proposed starting before existing untilDate must overlap"
    )



@pytest.fixture(autouse=True)
def _no_dnd_recalls(monkeypatch):
    """run() reads open do-not-drive recalls from ADP Athena once per run (A2c); the
    tests here are not about recalls, so they get none."""
    if _mod is not None:
        monkeypatch.setattr(_mod, '_open_dnd_recalls', lambda session, stage: {})


@pytest.fixture(autouse=True)
def _no_open_groundings(monkeypatch):
    """The sessions here are one MagicMock whose every Table is the plan table, so a
    groundings Query would return roster rows. A2b reads groundings with the dispatcher's
    rule (any row without returnedAt is open), which would read those rows as open
    groundings. A2b is tested on moto tables in test_live_tier_roster_eligibility.py and
    test_live_tier_roster_dnd_recalls.py; here no vehicle is grounded."""
    if _mod is not None:
        from simulation.live_tier import groundings_reader as _gr
        monkeypatch.setattr(_gr, 'open_grounding_ids', lambda table, vehicle_id: [])


# ── Guard-cleanup fixture (process guard is sticky) ───────────────────────────

@pytest.fixture(autouse=True)
def _unguard():
    """Uninstall the botocore process guard after each test (install is sticky)."""
    yield
    try:
        import readonly_guard as _rg
        _rg._uninstall_process_guard_for_tests()
    except Exception:
        pass


# ── Shared fixture helpers ─────────────────────────────────────────────────────

def _fleet_fixture():
    """4 fleets × 30 vehicles, 2 fweProvisioned per fleet (8 total).
    Returns (fleet_vehicles_dict, frozenset_of_fwe_vids).
    """
    fwe_ids: set = set()
    fleet_vehicles: dict = {}
    for fleet_id in _mod.DEMO_FLEETS:
        tag = fleet_id.replace('demo-', '').replace('-', '')[:6].upper()
        vehicles = []
        for j in range(30):
            vid = f'VEH-{tag}-{j:03d}'
            fwe = j < 2
            if fwe:
                fwe_ids.add(vid)
            vehicles.append({'vehicleId': vid, 'vin': f'VIN-{j:03d}',
                             'locationId': f'loc-{j % 5}', 'fuelType': 'BEV',
                             'fweProvisioned': fwe})
        fleet_vehicles[fleet_id] = vehicles
    return fleet_vehicles, frozenset(fwe_ids)


def _make_plan_tbl_mock(ranking_item=None, roster_items=None):
    """Return a MagicMock plan-table where get_item returns ranking_item and
    query returns roster_items (default empty)."""
    tbl = MagicMock()
    tbl.get_item.return_value = {'Item': ranking_item} if ranking_item else {}
    tbl.query.return_value = {'Items': roster_items or []}
    return tbl


def _make_session_mock(plan_tbl=None):
    """Return (session_mock, ddb_resource_mock) with plan_tbl wired."""
    ddb_res = MagicMock()
    if plan_tbl is not None:
        ddb_res.Table.return_value = plan_tbl
    sess = MagicMock()
    sess.resource.return_value = ddb_res
    return sess, ddb_res


# ── Test 1: dry run prints 7/7/6/5 and names the 8 FWE vehicles ───────────────

def test_dry_run_prints_fleet_allocations(monkeypatch, capsys):
    """Dry run prints exactly 7/7/6/5 at --size 25 and names all 8 FWE vehicles.

    Changed in lane L cycle 2: stub plan_tbl to answer cert/campaign/snapshot reads
    so A3 (FWE-only check) passes for all ranked vehicles (rule 2).
    """
    _require_mod()
    monkeypatch.setattr(_mod, 'RENTAL_IN_STEP1', True, raising=False)
    fleet_vehicles, fwe_ids = _fleet_fixture()
    monkeypatch.setattr(_mod, 'discover',     lambda s, st: fleet_vehicles, raising=False)
    monkeypatch.setattr(_mod, 'booked_share', lambda s, st, **kw: {'loc-any': 0.1}, raising=False)

    plan_tbl     = _make_plan_tbl_mock()
    _RC = {'campaignId': 'c', 'targetArn': 'all', 'status': 'RUNNING',
           'signalsToCollect': [{'name': 'VehicleSpeed'}]}
    plan_tbl.query.side_effect = (
        lambda **kw: {'Items': [_RC]} if 'IndexName' in kw else {'Items': []})
    plan_tbl.get_item.side_effect = (
        lambda **kw: {'Item': {'vehicleId': kw['Key']['vehicleId'], 'odometer': {'value': 50000}}}
        if 'vehicleId' in kw.get('Key', {}) else {})
    session_mock, _ = _make_session_mock(plan_tbl)

    boto3_mock = MagicMock()
    boto3_mock.Session.return_value = session_mock
    boto3_mock.client.return_value  = MagicMock()
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)

    with pytest.raises(SystemExit) as ei:
        _mod.run(['--size', '25'])
    assert ei.value.code == 0

    out  = capsys.readouterr().out
    alloc = _mod.SIZE_SPLIT[25]
    for fleet_id, n in alloc.items():
        assert f'{fleet_id}: {n}' in out, \
            f'expected "{fleet_id}: {n}" in output; got:\n{out}'
    for vid in fwe_ids:
        assert vid in out, f'FWE vehicle {vid} not named in dry-run output'


# ── Test 2: dry run installs process guard; put_item raises ───────────────────

def test_dry_run_guard_prevents_writes(monkeypatch, capsys):
    """Dry run installs the session-level guard; _install_dry_run_guard is called.

    Changed in lane L cycle 2: stub plan_tbl for cert/campaign/snapshot reads (rule 2).
    """
    _require_mod()

    fleet_vehicles, _ = _fleet_fixture()
    monkeypatch.setattr(_mod, 'discover',     lambda s, st: fleet_vehicles, raising=False)
    monkeypatch.setattr(_mod, 'booked_share', lambda s, st, **kw: {}, raising=False)

    guard_calls: list = []
    monkeypatch.setattr(_mod, '_install_dry_run_guard',
                        lambda session, stage: guard_calls.append(stage), raising=False)

    plan_tbl        = _make_plan_tbl_mock()
    _RC = {'campaignId': 'c', 'targetArn': 'all', 'status': 'RUNNING',
           'signalsToCollect': [{'name': 'VehicleSpeed'}]}
    plan_tbl.query.side_effect = (
        lambda **kw: {'Items': [_RC]} if 'IndexName' in kw else {'Items': []})
    plan_tbl.get_item.side_effect = (
        lambda **kw: {'Item': {'vehicleId': kw['Key']['vehicleId'], 'odometer': {'value': 50000}}}
        if 'vehicleId' in kw.get('Key', {}) else {})
    session_mock, _ = _make_session_mock(plan_tbl)
    boto3_mock      = MagicMock()
    boto3_mock.Session.return_value = session_mock
    boto3_mock.client.return_value  = MagicMock()
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)

    with pytest.raises(SystemExit) as ei:
        _mod.run(['--size', '25'])
    assert ei.value.code == 0
    assert guard_calls == ['staging'], (
        f'_install_dry_run_guard must be called once with stage "staging"; '
        f'got {guard_calls} — R1'
    )


def test_r1_session_guard_refuses_put_item():
    """R1: _install_dry_run_guard makes DDB put_item raise ReadOnlyViolation."""
    _require_mod()
    import boto3 as _b3
    from readonly_guard import ReadOnlyViolation
    session = _b3.Session(region_name='us-west-2')
    _mod._install_dry_run_guard(session, 'staging')
    ddb_client = session.client('dynamodb')
    with pytest.raises(ReadOnlyViolation):
        ddb_client.put_item(TableName='t', Item={'pk': {'S': 'v'}})


def test_r1_session_guard_refuses_different_athena_query():
    """R1: _install_dry_run_guard refuses StartQueryExecution with wrong QueryString."""
    _require_mod()
    import boto3 as _b3
    from readonly_guard import ReadOnlyViolation
    session = _b3.Session(region_name='us-west-2')
    _mod._install_dry_run_guard(session, 'staging')
    athena_client = session.client('athena', region_name='us-east-1')
    with pytest.raises(ReadOnlyViolation):
        athena_client.start_query_execution(
            QueryString='SELECT * FROM wrong_table',
            WorkGroup='cms-staging-analytics',
        )


def test_r3_fwe_cap_is_cluster_wide(monkeypatch, capsys):
    """R3: FWE_CAP is no longer a car-count limit (C6 fix: the cap is the planner's
    on running agents, not a car count).  With FWE_LIVE_DRIVES_ENABLED=True, every
    eligible vehicle (cert + campaign + snapshot) gets mode=fwe — regardless of fweProvisioned.

    Changed in lane L cycle 2: stub plan_tbl for cert/campaign/snapshot reads (rule 2).
    expected_fwe is now 25 (all selected vehicles): FWE tier gives every car mode=fwe.
    """
    _require_mod()
    monkeypatch.setattr(_mod, 'RENTAL_IN_STEP1', True, raising=False)
    from simulation.live_tier import planner as _planner
    monkeypatch.setattr(_planner, 'FWE_LIVE_DRIVES_ENABLED', True, raising=False)
    # rental: 7 FWE (fills its 7 slots), lastmile: 5 FWE + 2 non-FWE (fills its 7 slots)
    # field-service: 6 non-FWE, city-public: 5 non-FWE; all pass A3 with cert stubs
    def _fwe_fleet(tag, n_fwe, n_total):
        return [
            {'vehicleId': f'FWE-{tag}-{i:03d}', 'vin': f'V{i}', 'locationId': 'loc-0',
             'fuelType': 'BEV', 'fweProvisioned': True}
            for i in range(n_fwe)
        ] + [
            {'vehicleId': f'NON-{tag}-{i:03d}', 'vin': f'N{i}', 'locationId': 'loc-1',
             'fuelType': 'BEV', 'fweProvisioned': False}
            for i in range(n_total - n_fwe)
        ]
    fleet_vehicles = {
        'demo-rental-carshare':    _fwe_fleet('RNT', 7, 7),
        'demo-lastmile-delivery':  _fwe_fleet('LST', 5, 7),
        'demo-field-service':      _fwe_fleet('FLD', 0, 6),
        'demo-city-public':        _fwe_fleet('CTY', 0, 5),
    }
    monkeypatch.setattr(_mod, 'discover',     lambda s, st: fleet_vehicles, raising=False)
    monkeypatch.setattr(_mod, 'booked_share', lambda s, st, **kw: {'loc-any': 0.1}, raising=False)
    monkeypatch.setattr(_mod, '_install_dry_run_guard', lambda s, st: None, raising=False)

    plan_tbl        = _make_plan_tbl_mock()
    _RC = {'campaignId': 'c', 'targetArn': 'all', 'status': 'RUNNING',
           'signalsToCollect': [{'name': 'VehicleSpeed'}]}
    plan_tbl.query.side_effect = (
        lambda **kw: {'Items': [_RC]} if 'IndexName' in kw else {'Items': []})
    plan_tbl.get_item.side_effect = (
        lambda **kw: {'Item': {'vehicleId': kw['Key']['vehicleId'], 'odometer': {'value': 50000}}}
        if 'vehicleId' in kw.get('Key', {}) else {})
    session_mock, _ = _make_session_mock(plan_tbl)
    boto3_mock      = MagicMock()
    boto3_mock.Session.return_value = session_mock
    boto3_mock.client.return_value  = MagicMock()
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)

    with pytest.raises(SystemExit) as ei:
        _mod.run(['--size', '25'])
    assert ei.value.code == 0

    out = capsys.readouterr().out
    # All 25 selected vehicles get mode=fwe (FWE tier: every eligible car is fwe).
    fwe_mode_count = out.count('mode=fwe')
    expected_fwe = sum(_mod.SIZE_SPLIT[25].values())  # 25: all selected vehicles
    assert fwe_mode_count == expected_fwe, (
        f"C6 / lane L c2: all eligible cars must get mode=fwe in FWE tier; "
        f"expected {expected_fwe}, got {fwe_mode_count} fwe-mode vehicles."
    )


def test_r2_booked_share_query_uses_seconds_fleet_bookings_fleet_id():
    """R2: _BOOKED_SHARE_QUERY uses date_diff('second',...), fleet_bookings, fleet_id = ?."""
    _require_mod()
    q = _mod._BOOKED_SHARE_QUERY
    assert "date_diff('second'" in q, \
        f"query must use date_diff('second'...); got:\n{q}"
    assert "{database}.booking_requests" in q, \
        f"query must read booking_requests (fleet_bookings is ADP's product folder, not a table); got:\n{q}"
    assert "fleet_id = ?" in q, \
        f"query must filter fleet_id = ? (ExecutionParameter); got:\n{q}"
    assert "date_diff('hour'" not in q, \
        f"query must NOT use date_diff('hour'...); got:\n{q}"
    assert "date_parse(" not in q, \
        f"query must NOT use date_parse (start_at/end_at are timestamps); got:\n{q}"
    assert "COUNT(DISTINCT" not in q, \
        f"query must NOT count distinct VINs; share uses vehicle count from discover(); got:\n{q}"


def test_r1_session_guard_admits_exact_booked_share_query():
    """R1: _install_dry_run_guard admits the exact _BOOKED_SHARE_QUERY constant."""
    _require_mod()
    import boto3 as _b3
    from readonly_guard import ReadOnlyViolation
    session = _b3.Session(region_name='us-west-2')
    _mod._install_dry_run_guard(session, 'staging')
    athena_client = session.client('athena', region_name='us-east-1')
    database = 'adp_staging_fleet_rebalance'
    expected_query = _mod._BOOKED_SHARE_QUERY.format(database=database)
    try:
        athena_client.start_query_execution(
            QueryString=expected_query,
            WorkGroup='cms-staging-analytics',
            ExecutionParameters=["'2026-01-01'"],
        )
    except ReadOnlyViolation:
        pytest.fail('guard must NOT block the exact _BOOKED_SHARE_QUERY — R1')
    except Exception:
        pass  # network error is expected; only ReadOnlyViolation is a failure



# ── Test 3: --apply with FWE on never calls provision; writes mode=fwe rows ──────

def test_apply_fwe_on_never_provisions_writes_fwe_rows(monkeypatch):
    """--apply with FWE_LIVE_DRIVES_ENABLED=True must NEVER call provision_for_operator
    (FWE tier does not mint certificates) and must write roster rows with mode='fwe'.

    Changed in lane L cycle 2: test_apply_provisions_only_mqtt_direct (old behavior:
    provisions only mqtt_direct vehicles) → test_apply_fwe_on_never_provisions_writes_fwe_rows
    (new behavior: FWE tier never provisions, all eligible vehicles get mode=fwe).
    """
    _require_mod()
    import vehicle_cert_provision as _vcp
    import _lib.record_coverage as _rc
    from simulation.live_tier import planner as _planner
    monkeypatch.setattr(_planner, 'FWE_LIVE_DRIVES_ENABLED', True, raising=False)

    # Use fweProvisioned=True vehicles so cert check passes without DB (simpler stub)
    fleet_stub = {
        'demo-rental-carshare': [],
        'demo-lastmile-delivery': [
            {'vehicleId': f'VEH-LST-{i:03d}', 'vin': f'VL{i:03d}',
             'locationId': 'loc-0', 'fuelType': 'BEV', 'fweProvisioned': True,
             'fleetId': 'demo-lastmile-delivery'}
            for i in range(7)
        ],
        'demo-field-service': [], 'demo-city-public': [],
    }
    monkeypatch.setattr(_mod, 'discover', lambda s, st: fleet_stub, raising=False)
    monkeypatch.setattr(_mod, 'booked_share', lambda s, st, **kw: {'loc-any': 0.1},
                        raising=False)

    provision_calls: list = []
    monkeypatch.setattr(_vcp, 'provision_for_operator',
                        lambda s, **kw: (provision_calls.append(kw['vehicle_id']),
                                         _minted_result(kw['vehicle_id']))[1],
                        raising=False)

    plan_tbl = _make_plan_tbl_mock()
    _RC = {'campaignId': 'c', 'targetArn': 'all', 'status': 'RUNNING',
           'signalsToCollect': [{'name': 'VehicleSpeed'}]}
    plan_tbl.query.side_effect = (
        lambda **kw: {'Items': [_RC]} if 'IndexName' in kw else {'Items': []})
    plan_tbl.get_item.side_effect = (
        lambda **kw: {'Item': {'vehicleId': kw['Key']['vehicleId'], 'odometer': {'value': 50000}}}
        if 'vehicleId' in kw.get('Key', {}) else {})
    plan_tbl.put_item.return_value = {}
    put_items: list = []
    plan_tbl.put_item.side_effect = lambda Item, **kw: put_items.append(Item.copy())
    plan_tbl.update_item.return_value = {}

    session_mock, ddb_res = _make_session_mock(plan_tbl)
    session_mock.client.return_value = MagicMock()
    monkeypatch.setattr(_rc, 'put_interval', lambda *a, **kw: None, raising=False)
    monkeypatch.setattr(_rc, 'read_intervals', lambda tbl, vid: [], raising=False)

    class _FakeSTS:
        def get_caller_identity(self):
            return {'Account': _REAL_ACCT}
    boto3_mock = MagicMock()
    boto3_mock.Session.return_value = session_mock
    boto3_mock.client.return_value = _FakeSTS()
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)

    _mod.run(['--size', '25', '--apply', '--stage', _STAGE, '--account-id', _REAL_ACCT])

    assert provision_calls == [], (
        f'FWE tier must NEVER call provision_for_operator; got {provision_calls}'
    )
    fwe_rows = [p for p in put_items if p.get('mode') == 'fwe']
    assert fwe_rows, (
        'FWE tier must write roster rows with mode=fwe; no such rows found'
    )
    mqtt_rows = [p for p in put_items if p.get('mode') == 'mqtt_direct']
    assert mqtt_rows == [], (
        f'FWE tier must NOT write mqtt_direct rows; got {mqtt_rows}'
    )


# ── Test 4: removal of non-minted vehicle never calls retire ──────────────────

def test_removal_non_minted_no_retire():
    """build_removal_actions with minted_by_roster=False omits retire & secret deletion.
    Verified via _execute_removal action list (not AWS calls).
    """
    _require_mod()
    vid     = 'VEH-FWE-999'
    vehicle = {'vehicleId': vid, 'fleetId': 'demo-rental-carshare',
               'vin': 'VIN-FWE-999', 'mintedByRoster': False}
    actions = _mod.build_removal_actions(vehicle, removal_date='2026-10-04',
                                         minted_by_roster=False)
    kinds = [a['kind'] for a in actions]
    assert 'retire_certificate'     not in kinds, f'non-minted must not retire; got {kinds}'
    assert 'schedule_secret_deletion' not in kinds, f'non-minted must not delete secret; got {kinds}'
    # session close and roster delete must still be present
    assert 'roster_entry_delete'    in kinds, f'roster_entry_delete missing; got {kinds}'
    session_kinds = {'closing_depot_session', 'interval_close'}
    assert session_kinds & set(kinds), f'session close missing; got {kinds}'


# ── Test 5: frozen ranking reused on second run with different shares ──────────

def test_frozen_ranking_reused_on_second_run(monkeypatch):
    """Once stored, the frozen ranking is loaded on the second run even when
    booked_share returns different values.  Same vehicles must be selected."""
    _require_mod()
    monkeypatch.setattr(_mod, 'RENTAL_IN_STEP1', True, raising=False)
    fleet_vehicles, _ = _fleet_fixture()

    # First run: no stored ranking → computes from shares_A
    shares_A = {'loc-0': 0.9, 'loc-1': 0.1}
    stored: dict = {}

    def _load_ranking_spy(tbl):
        return stored.get('ranking')

    def _save_ranking_spy(tbl, ranking):
        stored['ranking'] = dict(ranking)
        stored['_saves']  = stored.get('_saves', 0) + 1

    monkeypatch.setattr(_mod, 'discover',       lambda s, st: fleet_vehicles, raising=False)
    monkeypatch.setattr(_mod, 'booked_share',   lambda s, st, **kw: shares_A, raising=False)
    monkeypatch.setattr(_mod, '_load_ranking',  _load_ranking_spy, raising=False)
    monkeypatch.setattr(_mod, '_save_ranking',  _save_ranking_spy, raising=False)

    plan_tbl        = _make_plan_tbl_mock()
    session_mock, ddb_res = _make_session_mock(plan_tbl)

    class _FakeSTS:
        def get_caller_identity(self):
            return {'Account': _REAL_ACCT}

    import vehicle_cert_provision as _vcp
    monkeypatch.setattr(_vcp, 'provision_for_operator', lambda s, **kw: _minted_result(kw['vehicle_id']), raising=False)

    # Stub record_coverage and plan put_item so apply path doesn't fail
    import _lib.record_coverage as _rc
    monkeypatch.setattr(_rc, 'put_interval', lambda *a, **kw: None, raising=False)
    plan_tbl.put_item.return_value = {}
    plan_tbl.query.return_value    = {'Items': []}

    boto3_mock1 = MagicMock()
    boto3_mock1.Session.return_value = session_mock
    boto3_mock1.client.return_value  = _FakeSTS()
    monkeypatch.setattr(_mod, 'boto3', boto3_mock1, raising=False)

    _mod.run(['--size', '25', '--apply', '--stage', _STAGE, '--account-id', _REAL_ACCT])

    assert stored.get('ranking'), 'ranking must be stored after first --apply run'
    # Count saves to detect mutant that recomputes each run
    save_count_after_run1 = stored.get('_saves', 0)

    # Second run: shares_B is completely different; ranking must come from store
    shares_B = {'loc-0': 0.0, 'loc-1': 0.99}
    monkeypatch.setattr(_mod, 'booked_share', lambda s, st, **kw: shares_B, raising=False)
    plan_tbl.query.return_value = {'Items': []}  # reset roster (already applied above)

    _mod.run(['--size', '25', '--apply', '--stage', _STAGE, '--account-id', _REAL_ACCT])

    # The stored ranking must not have changed (reused, not recomputed)
    assert stored.get('ranking') is not None
    # _save_ranking must have been called exactly once (run 1 only)
    assert stored.get('_saves', 0) == 1, \
        f'ranking must be saved exactly once; got {stored.get("_saves", 0)} saves — ' \
        f'mutant may be recomputing the ranking each run'
    for fid, n in _mod.SIZE_SPLIT[25].items():
        ranked = stored['ranking'].get(fid, [])
        vmap   = {v['vehicleId']: v for v in fleet_vehicles[fid]}
        run1   = [vid for vid in ranked if vid in vmap][:n]
        # run2 would produce the same set because it reads the same stored ranking
        assert run1, f'expected non-empty selection for {fid}'


def test_r4_rental_note_once_no_shares(monkeypatch, capsys):
    """R4: '[!] rental not ranked' printed once (rental only) when no shares; depot fleets silent.

    Changed in lane L cycle 2: stub plan_tbl for cert/campaign/snapshot reads (rule 2).
    """
    _require_mod()
    monkeypatch.setattr(_mod, 'RENTAL_IN_STEP1', True, raising=False)
    fleet_vehicles, _ = _fleet_fixture()
    monkeypatch.setattr(_mod, 'discover',     lambda s, st: fleet_vehicles, raising=False)
    monkeypatch.setattr(_mod, 'booked_share', lambda s, st, **kw: {}, raising=False)
    monkeypatch.setattr(_mod, '_install_dry_run_guard', lambda s, st: None, raising=False)

    plan_tbl        = _make_plan_tbl_mock()
    _RC = {'campaignId': 'c', 'targetArn': 'all', 'status': 'RUNNING',
           'signalsToCollect': [{'name': 'VehicleSpeed'}]}
    plan_tbl.query.side_effect = (
        lambda **kw: {'Items': [_RC]} if 'IndexName' in kw else {'Items': []})
    plan_tbl.get_item.side_effect = (
        lambda **kw: {'Item': {'vehicleId': kw['Key']['vehicleId'], 'odometer': {'value': 50000}}}
        if 'vehicleId' in kw.get('Key', {}) else {})
    session_mock, _ = _make_session_mock(plan_tbl)
    boto3_mock      = MagicMock()
    boto3_mock.Session.return_value = session_mock
    boto3_mock.client.return_value  = MagicMock()
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)

    with pytest.raises(SystemExit) as ei:
        _mod.run(['--size', '25'])
    assert ei.value.code == 0

    out = capsys.readouterr().out
    note = '[!] rental not ranked (no bookings)'
    count = out.count(note)
    assert count == 1, (
        f"note must appear exactly once; got {count} occurrences — R4"
    )
    # Must appear on the rental line, not on depot fleet lines
    for line in out.splitlines():
        if note in line:
            assert 'demo-rental-carshare' in line, (
                f"note must only appear on rental line; found on: {line!r} — R4"
            )



def test_r5_execute_removal_calls_remove_vehicle_credentials(monkeypatch):
    """R5: _execute_removal calls vehicle_iot_teardown.remove_vehicle_credentials,
    not the hand-written iot.update/delete_certificate or sm.delete_secret calls."""
    _require_mod()
    from simulation.live_tier import planner as _planner
    # FWE drives off: the FWE-off tier retires the certificate it minted (C-N3(b)).
    monkeypatch.setattr(_planner, 'FWE_LIVE_DRIVES_ENABLED', False, raising=False)
    import vehicle_iot_teardown as _iot_td
    from simulation.live_tier import plan_store as _ps

    calls: list = []
    monkeypatch.setattr(
        _iot_td, 'remove_vehicle_credentials',
        lambda iot, sm, cert_tbl, **kw: calls.append(kw),
        raising=False,
    )
    # Prevent query_items from looping on the plain MagicMock table
    monkeypatch.setattr(_ps, 'query_items', lambda tbl, date: [], raising=False)

    iot_mock = MagicMock()
    sm_mock  = MagicMock()

    def _table(name):
        tbl = MagicMock()
        tbl.query.return_value = {'Items': []}
        if 'fleet-enrollment' in name:
            tbl.get_item.return_value = {'Item': enrollment_item(
                'demo-rental-carshare', 'VEH-TEST-001')}
        elif 'fleet-locations' in name:
            tbl.get_item.return_value = {'Item': {
                'latitude': 37.7, 'longitude': -122.4}}
        elif 'vehicle-certificates' in name:   # the roster's certificate (c4 C1 evidence)
            tbl.get_item.return_value = {'Item': {
                'vehicleId': 'VEH-TEST-001', 'certificateId': 'cid-VEH-TEST-001'}}
        else:
            tbl.get_item.return_value = {}
        return tbl

    ddb_mock = MagicMock()
    ddb_mock.Table.side_effect = _table
    session_mock = MagicMock()
    session_mock.client.side_effect = lambda svc, **kw: (
        iot_mock if svc == 'iot' else sm_mock)
    session_mock.resource.return_value = ddb_mock

    import _lib.record_coverage as _rc
    monkeypatch.setattr(_rc, 'close_interval', lambda *a, **kw: None, raising=False)

    try:
        from simulation.live_tier import charging_session_writer as _cw
        monkeypatch.setattr(_cw, 'build_session', lambda **kw: {}, raising=False)
        monkeypatch.setattr(_cw, 'write_session', lambda tbl, s: None, raising=False)
    except Exception:
        pass

    roster_entry = {
        'vin': 'VTEST0001', 'fleetId': 'demo-rental-carshare',
        'addedAt': '2026-10-01', 'mintedByRoster': True,
        'mintedCertificateId': 'cid-VEH-TEST-001',
        'locationId': 'loc-1',
    }
    _mod._execute_removal(
        session_mock, 'staging', 'VEH-TEST-001', roster_entry, '2026-10-04',
        MagicMock(), ddb_mock,
    )

    assert calls, (
        'remove_vehicle_credentials must be called during retire_certificate action — R5'
    )
    assert calls[0].get('vehicle_id') == 'VEH-TEST-001', (
        f"remove_vehicle_credentials must receive correct vehicle_id; got {calls[0]}"
    )
    # Must NOT fall back to the old hand-written IoT calls
    assert iot_mock.update_certificate.call_count == 0, (
        'retire path must NOT call iot.update_certificate directly — R5'
    )
    assert sm_mock.delete_secret.call_count == 0, (
        'retire path must NOT call sm.delete_secret directly — R5'
    )



def test_r6_closing_session_uses_last_live_day_and_planner_rate(monkeypatch):
    """R6: closing depot session dated removal_date-1, 22:00-23:59Z, uses planner.DEPOT_CHARGE_KW,
    reads lat/lon from fleet-locations; raises if fleet-locations row absent."""
    _require_mod()
    from simulation.live_tier import planner as _planner

    captured: list = []

    def _fake_build_session(**kw):
        captured.append(kw)
        return kw

    def _fake_write_session(tbl, sess):
        pass

    import _lib.record_coverage as _rc
    monkeypatch.setattr(_rc, 'close_interval', lambda *a, **kw: None, raising=False)
    # Review c3: removal acts on the vehicle's own open live interval (real
    # coverageKey shape); without one there is nothing to close out.
    monkeypatch.setattr(_rc, 'read_intervals', lambda tbl, vid: [{'vehicleId': vid,
                        'coverageKey': 'live#2026-10-01', 'fromDate': '2026-10-01'}],
                        raising=False)

    try:
        from simulation.live_tier import charging_session_writer as _cw
        monkeypatch.setattr(_cw, 'build_session', _fake_build_session, raising=False)
        monkeypatch.setattr(_cw, 'write_session', _fake_write_session, raising=False)
    except Exception:
        pytest.skip('charging_session_writer not importable')

    from simulation.live_tier import plan_store as _ps
    monkeypatch.setattr(_ps, 'query_items',
                        lambda tbl, date: [{'vehicleId': 'VEH-LOC-001',
                                            'sk': 'item-1', 'kind': 'drive',
                                            'startSocPct': 30.0}],
                        raising=False)

    import vehicle_iot_teardown as _iot_td
    monkeypatch.setattr(_iot_td, 'remove_vehicle_credentials',
                        lambda *a, **kw: None, raising=False)

    # DDB table mock: enrollment returns locationId; fleet-locations returns lat/lon
    tables: dict = {}

    def _table(name):
        from unittest.mock import MagicMock
        tbl = MagicMock()
        tables[name] = tbl
        if 'fleet-enrollment' in name:
            tbl.get_item.return_value = {'Item': enrollment_item(
                'demo-rental-carshare', 'VEH-LOC-001')}
        elif 'fleet-locations' in name:
            tbl.get_item.return_value = {'Item': {
                'fleetId': 'demo-rental-carshare',
                'locationId': 'loc-depot',
                'latitude': 37.7749, 'longitude': -122.4194,
            }}
        elif 'live-plan' in name:
            tbl.query.return_value = {'Items': []}
        else:
            tbl.get_item.return_value = {}
            tbl.query.return_value = {'Items': []}
        return tbl

    session_mock = MagicMock()
    ddb_mock = MagicMock()
    ddb_mock.Table.side_effect = _table
    session_mock.client.return_value = MagicMock()
    session_mock.resource.return_value = ddb_mock

    roster_entry = {
        'vin': 'VTEST0001', 'fleetId': 'demo-rental-carshare',
        'addedAt': '2026-10-01', 'mintedByRoster': True,
        'batteryCapacityKwh': 75.0, 'locationId': 'loc-depot',
        'fuelType': 'BEV',
    }
    _mod._execute_removal(
        session_mock, 'staging', 'VEH-LOC-001', roster_entry, '2026-10-04',
        MagicMock(), ddb_mock,
    )

    assert captured, 'build_session must have been called — R6'
    sess = captured[0]
    # Date must be removal_date - 1 = 2026-10-03
    assert sess.get('start_at', '').startswith('2026-10-03'), (
        f"session start must be on removal_date-1 (2026-10-03); got {sess.get('start_at')} — R6"
    )
    assert sess.get('end_at', '').startswith('2026-10-03'), (
        f"session end must be on removal_date-1 (2026-10-03); got {sess.get('end_at')} — R6"
    )
    # Time window 22:00-23:59
    assert 'T22:00:00Z' in sess.get('start_at', ''), (
        f"session must start at 22:00:00Z; got {sess.get('start_at')} — R6"
    )
    assert 'T23:59:00Z' in sess.get('end_at', ''), (
        f"session must end at 23:59:00Z; got {sess.get('end_at')} — R6"
    )
    # Rate must be planner.DEPOT_CHARGE_KW
    assert sess.get('rate_kw') == _planner.DEPOT_CHARGE_KW, (
        f"rate_kw must be planner.DEPOT_CHARGE_KW={_planner.DEPOT_CHARGE_KW}; "
        f"got {sess.get('rate_kw')} — R6"
    )
    # lat/lon from fleet-locations (not 0,0)
    assert sess.get('latitude') != 0.0, \
        f"latitude must come from fleet-locations (not 0.0) — R6"
    assert sess.get('longitude') != 0.0, \
        f"longitude must come from fleet-locations (not 0.0) — R6"



def test_r7_tag_secret_only_when_roster_minted(monkeypatch):
    """R7: tag_resource called only for vehicles the roster actually minted (minted=True);
    vehicles with an existing cert (ProvisionError already_has_certificate) must NOT be tagged.

    Changed in lane L cycle 2: run with FWE_LIVE_DRIVES_ENABLED=False (the only tier
    that mints certificates; FWE-on tier uses pre-existing certs and never mints).
    """
    _require_mod()
    monkeypatch.setattr(_mod, 'RENTAL_IN_STEP1', True, raising=False)
    import vehicle_cert_provision as _vcp
    from simulation.live_tier import plan_store as _ps
    from simulation.live_tier import planner as _planner
    monkeypatch.setattr(_planner, 'FWE_LIVE_DRIVES_ENABLED', False, raising=False)

    monkeypatch.setattr(_ps, 'query_items', lambda tbl, date: [], raising=False)

    # One fleet, two vehicles: VEH-MINT-001 gets provisioned; VEH-EXIST-001 already has cert
    fleet_vehicles = {
        'demo-rental-carshare': [
            {'vehicleId': 'VEH-MINT-001', 'vin': 'VMINT', 'locationId': 'loc-0',
             'fuelType': 'BEV', 'fweProvisioned': False},
            {'vehicleId': 'VEH-EXIST-001', 'vin': 'VEXST', 'locationId': 'loc-0',
             'fuelType': 'BEV', 'fweProvisioned': False},
        ],
        'demo-lastmile-delivery':  [],
        'demo-field-service':       [],
        'demo-city-public':         [],
    }
    monkeypatch.setattr(_mod, 'discover',     lambda s, st: fleet_vehicles, raising=False)
    monkeypatch.setattr(_mod, 'booked_share', lambda s, st, **kw: {'loc-any': 0.1}, raising=False)

    from vehicle_cert_provision import ProvisionError

    def _provision(session, **kw):
        vid = kw['vehicle_id']
        if vid == 'VEH-EXIST-001':
            raise ProvisionError(409, 'already_has_certificate',
                                 'This vehicle already has an IoT certificate.')
        # VEH-MINT-001: succeeds (minted=True)
        return _minted_result(vid)

    monkeypatch.setattr(_vcp, 'provision_for_operator', _provision, raising=False)

    sm_mock = MagicMock()

    plan_tbl        = _make_plan_tbl_mock()
    session_mock, ddb_res = _make_session_mock(plan_tbl)
    session_mock.client.return_value = sm_mock

    import _lib.record_coverage as _rc
    monkeypatch.setattr(_rc, 'put_interval', lambda *a, **kw: None, raising=False)
    plan_tbl.put_item.return_value = {}
    plan_tbl.query.return_value    = {'Items': []}

    class _FakeSTS:
        def get_caller_identity(self):
            return {'Account': _REAL_ACCT}

    boto3_mock = MagicMock()
    boto3_mock.Session.return_value = session_mock
    boto3_mock.client.return_value  = _FakeSTS()
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)

    _mod.run(['--size', '25', '--apply', '--stage', _STAGE, '--account-id', _REAL_ACCT])

    tagged_ids = set()
    for c in sm_mock.tag_resource.call_args_list:
        sid = (c.kwargs.get('SecretId') or
               (c.args[0] if c.args else ''))
        if sid:
            tagged_ids.add(sid.split('/')[-1])

    assert 'VEH-MINT-001' in tagged_ids, (
        f'minted vehicle VEH-MINT-001 must be tagged; tagged={tagged_ids} — R7'
    )
    assert 'VEH-EXIST-001' not in tagged_ids, (
        f'pre-existing cert vehicle VEH-EXIST-001 must NOT be tagged; tagged={tagged_ids} — R7'
    )



@pytest.mark.parametrize('rental_in_step1', [True, False])
def test_without_bookings_rental_is_neither_applied_nor_emptied(monkeypatch, rental_in_step1):
    """Architect check (2026-10-10): no booked shares and no frozen ranking means
    rental is not ranked. --apply then opens nothing for rental, freezes nothing,
    and removes no existing rental roster entry (an Athena outage at a later step
    must not empty the rental live set); the depot fleets are still applied.
    Review c2: run with rental enabled (the unranked branch) and at the step-1
    default (rental out), so neither branch can drop its skip unnoticed.

    Changed in lane L cycle 2: stub plan_tbl for cert/campaign/snapshot reads (rule 2).
    VEH-D-001 has fweProvisioned=True and FWE_LIVE_DRIVES_ENABLED=True; stubs supply
    a RUNNING campaign and odometer so it passes A3 and gets opened with mode=fwe.
    """
    _require_mod()
    monkeypatch.setattr(_mod, 'RENTAL_IN_STEP1', rental_in_step1, raising=False)
    import vehicle_cert_provision as _vcp
    from simulation.live_tier import plan_store as _ps
    import _lib.record_coverage as _rc
    # A1 fix: VEH-D-001 has fweProvisioned=True; set flag True so it passes
    # the eligibility check (this test is about rental vs depot, not FWE).
    from simulation.live_tier import planner as _planner
    monkeypatch.setattr(_planner, 'FWE_LIVE_DRIVES_ENABLED', True, raising=False)

    monkeypatch.setattr(_ps, 'query_items', lambda tbl, date: [], raising=False)
    fleet_vehicles = {
        'demo-rental-carshare': [
            {'vehicleId': 'VEH-R-NEW', 'vin': 'VRNEW', 'locationId': 'loc-0',
             'fuelType': 'BEV', 'fweProvisioned': False}],
        'demo-lastmile-delivery': [
            {'vehicleId': 'VEH-D-001', 'vin': 'VD001', 'locationId': 'dep-0',
             'fuelType': 'BEV', 'fweProvisioned': True}],
        'demo-field-service': [],
        'demo-city-public': [],
    }
    monkeypatch.setattr(_mod, 'discover', lambda s, st: fleet_vehicles, raising=False)
    monkeypatch.setattr(_mod, 'booked_share', lambda s, st, **kw: {}, raising=False)
    monkeypatch.setattr(_vcp, 'provision_for_operator', lambda session, **kw: _minted_result(kw['vehicle_id']), raising=False)
    opened, removed = [], []
    monkeypatch.setattr(_rc, 'put_interval',
                        lambda *a, **kw: opened.append(kw.get('vehicle_id')), raising=False)
    monkeypatch.setattr(_mod, '_execute_removal',
                        lambda session, stage, vid, *a, **kw: removed.append(vid), raising=False)
    saves = []
    monkeypatch.setattr(_mod, '_save_ranking', lambda tbl, r: saves.append(r), raising=False)

    plan_tbl = _make_plan_tbl_mock()
    session_mock, _ddb = _make_session_mock(plan_tbl)
    session_mock.client.return_value = MagicMock()
    plan_tbl.put_item.return_value = {}
    # An existing rental roster entry that must survive.
    _EXISTING = [{'planDate': 'roster', 'sk': 'VEH-R-OLD', 'vehicleId': 'VEH-R-OLD',
                  'fleetId': 'demo-rental-carshare', 'mode': 'mqtt_direct', 'mintedByRoster': True}]
    _RC2 = {'campaignId': 'c', 'targetArn': 'all', 'status': 'RUNNING',
            'signalsToCollect': [{'name': 'VehicleSpeed'}]}
    plan_tbl.query.side_effect = (
        lambda **kw: {'Items': [_RC2]} if 'IndexName' in kw else {'Items': _EXISTING})
    plan_tbl.get_item.side_effect = (
        lambda **kw: {'Item': {'vehicleId': kw['Key']['vehicleId'], 'odometer': {'value': 50000}}}
        if 'vehicleId' in kw.get('Key', {}) else {})

    class _FakeSTS:
        def get_caller_identity(self):
            return {'Account': _REAL_ACCT}

    boto3_mock = MagicMock()
    boto3_mock.Session.return_value = session_mock
    boto3_mock.client.return_value = _FakeSTS()
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)

    _mod.run(['--size', '25', '--apply', '--stage', _STAGE, '--account-id', _REAL_ACCT])

    assert 'VEH-R-NEW' not in opened, f'rental opened without bookings: {opened}'
    assert 'VEH-R-OLD' not in removed, f'existing rental entry removed on an outage: {removed}'
    assert 'VEH-D-001' in opened, f'depot fleets must still be applied: {opened}'
    assert saves == [], f'no ranking may be frozen without booked shares: {saves}'



# ── Helpers shared across new tests ───────────────────────────────────────────

def enrollment_item(fleet_id, vehicle_id, enrolled_at='2026-10-01T00:00:00Z'):
    """Real fleet-enrollment row shape: PK, SK, fleetId, vehicleId, enrolledAt only."""
    return {
        'PK': f'FLEET#{fleet_id}',
        'SK': f'VEHICLE#{vehicle_id}',
        'fleetId': fleet_id,
        'vehicleId': vehicle_id,
        'enrolledAt': enrolled_at,
    }


# ── C1: discover() reads vin/locationId/fuelType from vehicles table ───────────

def test_c1_discover_reads_vehicle_attrs_from_vehicles_table():
    """C1: discover() reads vin, locationId, fuelType via BatchGetItem on storage-vehicles.
    Enrollment rows carry only PK/SK/fleetId/vehicleId/enrolledAt (no vin/locationId/fuelType).
    Probe P2: booked_share gets a non-empty locationId once this fix lands."""
    _require_mod()
    fleet_id = 'demo-rental-carshare'
    vid = 'VEH-C1-001'
    vin = 'C1VIN17CHARTEST001'  # distinct from vehicleId — proves vehicles table is read

    enr_row = enrollment_item(fleet_id, vid)  # no vin/locationId/fuelType
    veh_row = {
        'vehicleId': vid, 'vin': vin,
        'locationId': 'LOC-A', 'fuelType': 'BEV', 'batteryCapacityKwh': '75',
    }
    veh_tbl = f'cms-staging-storage-vehicles'

    def _table(name):
        t = MagicMock()
        if 'fleet-enrollment' in name:
            t.query.return_value = {'Items': [enr_row]}
        elif 'vehicle-certificates' in name:
            t.get_item.return_value = {}
        else:  # live-plan and others
            t.query.return_value = {'Items': []}
            t.get_item.return_value = {}
        return t

    ddb_res = MagicMock()
    ddb_res.Table.side_effect = _table
    ddb_res.batch_get_item.return_value = {
        'Responses': {veh_tbl: [veh_row]},
        'UnprocessedKeys': {},
    }
    session_mock = MagicMock()
    session_mock.resource.return_value = ddb_res

    result = _mod.discover(session_mock, 'staging')
    vehicles = result.get(fleet_id, [])
    assert vehicles, 'discover() must return at least one vehicle — C1'
    v = vehicles[0]
    assert v['vin'] == vin, (
        f"vin must come from vehicles table (got {v['vin']!r}); "
        "enrollment rows have no vin field — C1"
    )
    assert v['locationId'] == 'LOC-A', (
        f"locationId must come from vehicles table (got {v['locationId']!r}) — C1"
    )
    assert v['vin'] != v['vehicleId'], (
        f"vin ({v['vin']!r}) must differ from vehicleId ({v['vehicleId']!r}) — C1"
    )



# ── C2: already_has_certificate matched via exc.reason, not str(exc) ───────────

def test_c2_already_has_certificate_matched_by_exc_reason(monkeypatch):
    """C2: when provision_for_operator raises the real ProvisionError
    (reason='already_has_certificate', message='This vehicle already has an IoT certificate.'),
    run() must treat the vehicle as pre-existing (minted=False, no tag_resource call).
    The old str(exc) check fails because str(exc) == message which does not contain 'already_has_certificate'.
    """
    _require_mod()
    import vehicle_cert_provision as _vcp
    from vehicle_cert_provision import ProvisionError

    fleet_vehicles = {
        'demo-rental-carshare': [
            {'vehicleId': 'VEH-C2-PREEXIST', 'vin': 'C2VIN17PREEXIST01',
             'locationId': 'loc-0', 'fuelType': 'BEV', 'batteryCapacityKwh': 75.0,
             'fweProvisioned': False},
        ],
        'demo-lastmile-delivery': [], 'demo-field-service': [], 'demo-city-public': [],
    }
    monkeypatch.setattr(_mod, 'discover',     lambda s, st: fleet_vehicles, raising=False)
    monkeypatch.setattr(_mod, 'booked_share', lambda s, st, **kw: {'loc-any': 0.1}, raising=False)

    # Real _refuse-shaped error: reason='already_has_certificate', message has no code in it
    def _provision(session, **kw):
        raise ProvisionError(409, 'already_has_certificate',
                             'This vehicle already has an IoT certificate.')

    monkeypatch.setattr(_vcp, 'provision_for_operator', _provision, raising=False)

    sm_mock = MagicMock()
    plan_tbl = _make_plan_tbl_mock()
    session_mock, ddb_res = _make_session_mock(plan_tbl)
    session_mock.client.return_value = sm_mock
    plan_tbl.query.return_value = {'Items': []}

    import _lib.record_coverage as _rc
    monkeypatch.setattr(_rc, 'put_interval', lambda *a, **kw: None, raising=False)
    plan_tbl.put_item.return_value = {}

    class _FakeSTS:
        def get_caller_identity(self):
            return {'Account': _REAL_ACCT}

    boto3_mock = MagicMock()
    boto3_mock.Session.return_value = session_mock
    boto3_mock.client.return_value = _FakeSTS()
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)

    # Must not raise — old str(exc) check would raise here because the real message
    # 'This vehicle already has an IoT certificate.' does not contain 'already_has_certificate'
    _mod.run(['--size', '25', '--apply', '--stage', _STAGE, '--account-id', _REAL_ACCT])

    # pre-existing cert: minted=False → tag_resource must NOT be called
    assert sm_mock.tag_resource.call_count == 0, (
        f'pre-existing cert vehicle must not be tagged; tag_resource called '
        f'{sm_mock.tag_resource.call_count} times — C2'
    )



# ── W1: _load_ranking raises on DDB error; _save_ranking conditional; booked_share {} on any fail

def test_w1_load_ranking_raises_on_ddb_error():
    """W1: _load_ranking must propagate DynamoDB exceptions (throttle/denied) rather than
    returning None so a re-run doesn't silently re-freeze the ranking."""
    _require_mod()
    tbl = MagicMock()
    tbl.get_item.side_effect = Exception('ProvisionedThroughputExceededException')
    with pytest.raises(Exception, match='ProvisionedThroughputExceededException'):
        _mod._load_ranking(tbl)


def test_w1_save_ranking_conditional_refuses_second_write():
    """W1: _save_ranking uses ConditionExpression so a re-run cannot overwrite a frozen ranking."""
    _require_mod()
    from botocore.exceptions import ClientError
    tbl = MagicMock()
    # Simulate ConditionalCheckFailedException on second call
    err_resp = {'Error': {'Code': 'ConditionalCheckFailedException', 'Message': 'x'}}
    tbl.put_item.side_effect = ClientError(err_resp, 'PutItem')
    with pytest.raises(ClientError, match='ConditionalCheckFailedException'):
        _mod._save_ranking(tbl, {'demo-rental-carshare': []})
    # The call must include a ConditionExpression kwarg
    call_kwargs = tbl.put_item.call_args_list[0].kwargs or {}
    if not call_kwargs:
        call_kwargs = {k: v for k, v in zip(
            tbl.put_item.call_args_list[0][1], tbl.put_item.call_args_list[0][1].values()
        )}
    put_call = tbl.put_item.call_args
    assert put_call is not None
    # ConditionExpression must be present (either as kwarg or in Item-level merge)
    call_repr = str(put_call)
    assert 'ConditionExpression' in call_repr or 'not_exists' in call_repr, (
        '_save_ranking must use ConditionExpression to prevent re-freeze — W1'
    )


def test_w1_booked_share_returns_empty_on_any_fleet_failure():
    """W1: booked_share must return {} (not partial results) when any fleet query raises.
    Without the fix, fleet-1's successful result is returned even when fleet-2 raises."""
    _require_mod()

    fleet_vehicles = {
        'demo-rental-carshare': [
            {'vehicleId': 'VEH-R-001', 'locationId': 'loc-A', 'vin': 'V001',
             'fuelType': 'BEV', 'batteryCapacityKwh': 75.0, 'fweProvisioned': False}],
        'demo-lastmile-delivery': [
            {'vehicleId': 'VEH-L-001', 'locationId': 'loc-B', 'vin': 'V002',
             'fuelType': 'BEV', 'batteryCapacityKwh': 75.0, 'fweProvisioned': False}],
        'demo-field-service': [], 'demo-city-public': [],
    }

    call_count = {'n': 0}
    def _start_query(**kw):
        call_count['n'] += 1
        if call_count['n'] >= 2:
            raise Exception('Athena service error on second fleet')
        return {'QueryExecutionId': 'qe-001'}

    # Fleet 1 query returns loc-A with 100 hours (non-empty partial result)
    athena_mock = MagicMock()
    athena_mock.start_query_execution.side_effect = _start_query
    athena_mock.get_query_execution.return_value = {
        'QueryExecution': {'Status': {'State': 'SUCCEEDED'}}}
    athena_mock.get_query_results.return_value = {
        'ResultSet': {
            'ResultSetMetadata': {'ColumnInfo': [
                {'Label': 'location_id'}, {'Label': 'hours'}]},
            'Rows': [
                # header row
                {'Data': [{'VarCharValue': 'location_id'}, {'VarCharValue': 'hours'}]},
                # data row: loc-A with 100 hours
                {'Data': [{'VarCharValue': 'loc-A'}, {'VarCharValue': '100.0'}]},
            ],
        }}

    session_mock = MagicMock()
    session_mock.client.return_value = athena_mock

    result = _mod.booked_share(session_mock, 'staging', fleet_vehicles=fleet_vehicles)
    assert result == {}, (
        f'booked_share must return {{}} when any fleet query fails (not partial {{loc-A: ...}}); '
        f'got {result!r} — W1'
    )



# ── W2: ranking row stored under planDate='roster-meta', not 'roster' ─────────

def test_w2_ranking_row_stored_under_roster_meta_not_roster():
    """W2: _save_ranking must write planDate='roster-meta' so read_roster (which queries
    planDate='roster') does not return the ranking row and the planner never plans vehicleId=None."""
    _require_mod()
    saved_items = []
    tbl = MagicMock()
    tbl.put_item.side_effect = lambda Item, **kw: saved_items.append(Item)

    _mod._save_ranking(tbl, {'demo-rental-carshare': ['VEH-A', 'VEH-B']})

    assert saved_items, '_save_ranking must call put_item — W2'
    plan_date = saved_items[0].get('planDate')
    assert plan_date == 'roster-meta', (
        f"ranking row planDate must be 'roster-meta' (not 'roster') so read_roster "
        f"cannot return it; got planDate={plan_date!r} — W2"
    )



# ── W3: dry run prints selected/target and exits non-zero when fleet is short ──

def test_w3_dry_run_prints_selected_count_and_exits_nonzero_when_short(monkeypatch, capsys):
    """W3: dry run must print the SELECTED count (not just the target SIZE_SPLIT[n])
    and exit non-zero when any fleet is short. Without the fix, a fleet returning fewer
    vehicles than the target still prints the target number (M2 survived).

    Changed in lane L cycle 2: stub plan_tbl for cert/campaign/snapshot reads (rule 2).
    All fweProvisioned=False vehicles pass A3 via cert/campaign/snapshot stubs.
    """
    _require_mod()
    monkeypatch.setattr(_mod, 'RENTAL_IN_STEP1', True, raising=False)
    # Supply only 3 vehicles for rental (target=7) — fleet is short
    fleet_vehicles = {
        'demo-rental-carshare': [
            {'vehicleId': f'VEH-R-{i:03d}', 'vin': f'VRNVIN{i:03d}', 'locationId': f'loc-{i}',
             'fuelType': 'BEV', 'batteryCapacityKwh': 75.0, 'fweProvisioned': False}
            for i in range(3)  # only 3, target is 7
        ],
        'demo-lastmile-delivery': [
            {'vehicleId': f'VEH-L-{i:03d}', 'vin': f'VLNVIN{i:03d}', 'locationId': f'loc-{i}',
             'fuelType': 'BEV', 'batteryCapacityKwh': 75.0, 'fweProvisioned': False}
            for i in range(7)
        ],
        'demo-field-service': [
            {'vehicleId': f'VEH-F-{i:03d}', 'vin': f'VFNVIN{i:03d}', 'locationId': f'loc-{i}',
             'fuelType': 'BEV', 'batteryCapacityKwh': 75.0, 'fweProvisioned': False}
            for i in range(6)
        ],
        'demo-city-public': [
            {'vehicleId': f'VEH-C-{i:03d}', 'vin': f'VCNVIN{i:03d}', 'locationId': f'loc-{i}',
             'fuelType': 'BEV', 'batteryCapacityKwh': 75.0, 'fweProvisioned': False}
            for i in range(5)
        ],
    }
    monkeypatch.setattr(_mod, 'discover',     lambda s, st: fleet_vehicles, raising=False)
    monkeypatch.setattr(_mod, 'booked_share', lambda s, st, **kw: {'loc-any': 0.1}, raising=False)
    monkeypatch.setattr(_mod, '_install_dry_run_guard', lambda s, st: None, raising=False)

    plan_tbl = _make_plan_tbl_mock()
    _RC = {'campaignId': 'c', 'targetArn': 'all', 'status': 'RUNNING',
           'signalsToCollect': [{'name': 'VehicleSpeed'}]}
    plan_tbl.query.side_effect = (
        lambda **kw: {'Items': [_RC]} if 'IndexName' in kw else {'Items': []})
    plan_tbl.get_item.side_effect = (
        lambda **kw: {'Item': {'vehicleId': kw['Key']['vehicleId'], 'odometer': {'value': 50000}}}
        if 'vehicleId' in kw.get('Key', {}) else {})
    session_mock, _ = _make_session_mock(plan_tbl)
    boto3_mock = MagicMock()
    boto3_mock.Session.return_value = session_mock
    boto3_mock.client.return_value = MagicMock()
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)

    with pytest.raises(SystemExit) as ei:
        _mod.run(['--size', '25'])
    # Must exit non-zero because rental fleet is short (3 of 7)
    assert ei.value.code != 0, (
        f'dry run must exit non-zero when a fleet is short (got exit {ei.value.code}) — W3'
    )
    out = capsys.readouterr().out
    # Must print '3/7' not just '7'
    assert '3/7' in out, (
        f'dry run must print selected/target (3/7); got:\n{out} — W3'
    )



# ── W4: closing session targets day_start_soc(vehicleId, addedAt) ─────────────

def test_w4_closing_session_target_uses_day_start_soc_not_start_soc_pct(monkeypatch):
    """W4: closing depot session must target day_start_soc(vehicleId, addedAt) not START_SOC_PCT.
    A vehicle that entered the tier at 40 % SoC must be returned to 40 %, not 80 %."""
    _require_mod()
    from simulation.live_tier import planner as _planner
    from simulation.live_tier import plan_store as _ps

    # day_start_soc is deterministic — compute the expected value for VEH-W4-001, '2026-10-01'
    expected_target = _planner.day_start_soc('VEH-W4-001', '2026-10-01')
    # Must not equal START_SOC_PCT (80) for this to be a meaningful test
    assert expected_target != _planner.START_SOC_PCT, (
        f'test setup: day_start_soc must differ from START_SOC_PCT for VEH-W4-001/2026-10-01; '
        f'got {expected_target} — adjust the vehicleId if they happen to collide'
    )

    captured = []

    import _lib.record_coverage as _rc
    monkeypatch.setattr(_rc, 'close_interval', lambda *a, **kw: None, raising=False)
    # Review c3: removal acts on the vehicle's own open live interval (real
    # coverageKey shape); without one there is nothing to close out.
    monkeypatch.setattr(_rc, 'read_intervals', lambda tbl, vid: [{'vehicleId': vid,
                        'coverageKey': 'live#2026-10-01', 'fromDate': '2026-10-01'}],
                        raising=False)
    monkeypatch.setattr(_ps, 'query_items',
                        lambda tbl, date: [{'vehicleId': 'VEH-W4-001', 'sk': 'i-1',
                                            'kind': 'drive', 'startSocPct': 30.0}],
                        raising=False)

    try:
        from simulation.live_tier import charging_session_writer as _cw
        monkeypatch.setattr(_cw, 'build_session',
                            lambda **kw: captured.append(kw) or kw, raising=False)
        monkeypatch.setattr(_cw, 'write_session', lambda tbl, s: None, raising=False)
    except Exception:
        pytest.skip('charging_session_writer not importable')

    import vehicle_iot_teardown as _iot_td
    monkeypatch.setattr(_iot_td, 'remove_vehicle_credentials',
                        lambda *a, **kw: None, raising=False)

    def _table(name):
        t = MagicMock()
        if 'fleet-enrollment' in name:
            t.get_item.return_value = {'Item': enrollment_item(
                'demo-rental-carshare', 'VEH-W4-001')}
        elif 'fleet-locations' in name:
            t.get_item.return_value = {'Item': {
                'fleetId': 'demo-rental-carshare', 'locationId': 'loc-depot',
                'latitude': 37.7, 'longitude': -122.4}}
        else:
            t.query.return_value = {'Items': []}
            t.get_item.return_value = {}
        return t

    ddb_mock = MagicMock()
    ddb_mock.Table.side_effect = _table
    session_mock = MagicMock()
    session_mock.client.return_value = MagicMock()
    session_mock.resource.return_value = ddb_mock

    roster_entry = {
        'vin': 'W4VIN17CHARS0001', 'fleetId': 'demo-rental-carshare',
        'addedAt': '2026-10-01', 'mintedByRoster': True, 'batteryCapacityKwh': 75.0,
        'locationId': 'loc-depot', 'fuelType': 'BEV',
    }
    _mod._execute_removal(
        session_mock, 'staging', 'VEH-W4-001', roster_entry, '2026-10-04',
        MagicMock(), ddb_mock,
    )

    assert captured, 'build_session must have been called — W4'
    soc_after = captured[0].get('soc_after')
    assert soc_after == pytest.approx(expected_target, abs=0.01), (
        f'closing session soc_after must be day_start_soc(VEH-W4-001, 2026-10-01)='
        f'{expected_target:.2f}, not START_SOC_PCT={_planner.START_SOC_PCT} — W4'
    )



# ── W8: check_interval_overlap called on read_intervals before put_interval ───

def test_w8_run_raises_overlap_error_when_live_interval_already_open(monkeypatch, capsys):
    """W8: run() must call check_interval_overlap on read_intervals BEFORE put_interval
    so an open live interval raises OverlapError even when put_interval is stubbed.
    Without the fix, check_interval_overlap is dead code; existing tests stub put_interval,
    so the overlap is never detected and the mutation survives.

    Changed in lane L cycle 2: update _table() to provide cert/campaign/snapshot stubs
    for A3 check (fweProvisioned=False vehicle needs cert+campaign+snapshot to pass).
    """
    _require_mod()
    monkeypatch.setattr(_mod, 'RENTAL_IN_STEP1', True, raising=False)
    from _lib.record_coverage import OverlapError

    import vehicle_cert_provision as _vcp
    from simulation.live_tier import plan_store as _ps
    import _lib.record_coverage as _rc

    monkeypatch.setattr(_ps, 'query_items', lambda tbl, date: [], raising=False)
    monkeypatch.setattr(_vcp, 'provision_for_operator', lambda s, **kw: _minted_result(kw['vehicle_id']), raising=False)
    # Stub put_interval (as existing tests do) — without the fix this silences the overlap
    monkeypatch.setattr(_rc, 'put_interval', lambda *a, **kw: None, raising=False)

    fleet_vehicles = {
        'demo-rental-carshare': [
            {'vehicleId': 'VEH-W8-001', 'vin': 'W8VIN17CHARS0001', 'locationId': 'loc-0',
             'fuelType': 'BEV', 'batteryCapacityKwh': 75.0, 'fweProvisioned': False},
        ],
        'demo-lastmile-delivery': [], 'demo-field-service': [], 'demo-city-public': [],
    }
    monkeypatch.setattr(_mod, 'discover',     lambda s, st: fleet_vehicles, raising=False)
    monkeypatch.setattr(_mod, 'booked_share', lambda s, st, **kw: {'loc-any': 0.1}, raising=False)

    # coverage table returns an OPEN live interval for VEH-W8-001
    open_live_row = {
        'vehicleId': 'VEH-W8-001',
        'coverageKey': 'live#2026-09-01',
        'fromDate': '2026-09-01',
        'writer': 'live_tier_roster', 'writerVersion': '1.0',
        # no untilDate — open interval
    }

    def _table(name):
        t = MagicMock()
        if 'record-coverage' in name:
            # read_intervals queries this table; return the open live row
            t.query.return_value = {'Items': [open_live_row]}
        elif 'campaigns' in name:
            # A3 campaign check: return a RUNNING campaign for targetArn-index queries
            _rc2 = {'campaignId': 'c', 'targetArn': 'all', 'status': 'RUNNING',
                    'signalsToCollect': [{'name': 'VehicleSpeed'}]}
            t.query.side_effect = (
                lambda **kw: {'Items': [_rc2]} if 'IndexName' in kw else {'Items': []})
            t.get_item.return_value = {}
        elif 'vehicle-certificates' in name or 'vehicle-snapshot' in name:
            # A3 cert/snapshot checks
            t.get_item.return_value = {'Item': {'vehicleId': 'VEH-W8-001',
                                                 'odometer': {'value': 50000}}}
        else:
            t.query.return_value = {'Items': []}
            t.get_item.return_value = {}
        return t

    ddb_res = MagicMock()
    plan_tbl = MagicMock()
    plan_tbl.query.return_value = {'Items': []}
    plan_tbl.put_item.return_value = {}

    def _Table(name):
        if 'live-plan' in name:
            return plan_tbl
        return _table(name)

    ddb_res.Table.side_effect = _Table
    session_mock = MagicMock()
    session_mock.resource.return_value = ddb_res
    session_mock.client.return_value = MagicMock()

    class _FakeSTS:
        def get_caller_identity(self):
            return {'Account': _REAL_ACCT}

    boto3_mock = MagicMock()
    boto3_mock.Session.return_value = session_mock
    boto3_mock.client.return_value = _FakeSTS()
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)

    # Review c3 (F2): an add failure is reported per vehicle and the run exits 1,
    # instead of a traceback that stops every later vehicle and fleet.
    with pytest.raises(SystemExit) as ei:
        _mod.run(['--size', '25', '--apply', '--stage', _STAGE, '--account-id', _REAL_ACCT])
    assert ei.value.code == 1
    assert 'OverlapError' in capsys.readouterr().out



# ── W9: _execute_removal with mintedByRoster=False never calls remove_vehicle_credentials ─────

def test_w9_execute_removal_non_minted_does_not_call_remove_vehicle_credentials(monkeypatch):
    """W9: _execute_removal with mintedByRoster=False must NOT call remove_vehicle_credentials.
    Without this test, M6 (always minted=True) survives — FWE certs would be revoked on removal."""
    _require_mod()
    import vehicle_iot_teardown as _iot_td
    from simulation.live_tier import plan_store as _ps
    import _lib.record_coverage as _rc

    cred_calls = []
    monkeypatch.setattr(
        _iot_td, 'remove_vehicle_credentials',
        lambda *a, **kw: cred_calls.append(kw),
        raising=False,
    )
    monkeypatch.setattr(_ps, 'query_items', lambda tbl, date: [], raising=False)
    monkeypatch.setattr(_rc, 'close_interval', lambda *a, **kw: None, raising=False)

    try:
        from simulation.live_tier import charging_session_writer as _cw
        monkeypatch.setattr(_cw, 'build_session', lambda **kw: kw, raising=False)
        monkeypatch.setattr(_cw, 'write_session', lambda tbl, s: None, raising=False)
    except Exception:
        pass

    def _table(name):
        t = MagicMock()
        if 'fleet-enrollment' in name:
            t.get_item.return_value = {'Item': enrollment_item(
                'demo-rental-carshare', 'VEH-W9-FWE')}
        elif 'fleet-locations' in name:
            t.get_item.return_value = {'Item': {
                'latitude': 37.7, 'longitude': -122.4}}
        else:
            t.query.return_value = {'Items': []}
            t.get_item.return_value = {}
        return t

    ddb_mock = MagicMock()
    ddb_mock.Table.side_effect = _table
    session_mock = MagicMock()
    session_mock.client.return_value = MagicMock()
    session_mock.resource.return_value = ddb_mock

    roster_entry = {
        'vin': 'W9VIN17CHARS0001', 'fleetId': 'demo-rental-carshare',
        'addedAt': '2026-10-01', 'mintedByRoster': False,  # NOT minted by roster
        'locationId': 'loc-depot',
    }
    _mod._execute_removal(
        session_mock, 'staging', 'VEH-W9-FWE', roster_entry, '2026-10-04',
        MagicMock(), ddb_mock,
    )

    assert cred_calls == [], (
        f'_execute_removal with mintedByRoster=False must not call '
        f'remove_vehicle_credentials; called {len(cred_calls)} time(s) — W9'
    )



# ── W10: guard refuses wrong workgroup; process guard installed ────────────────

def test_w10_guard_refuses_wrong_workgroup():
    """W10: _install_dry_run_guard must refuse StartQueryExecution whose WorkGroup
    differs from the pinned CMS workgroup for the stage.
    Without this test, M1 (workgroup check removed) survives."""
    _require_mod()
    import boto3 as _b3
    from readonly_guard import ReadOnlyViolation
    session = _b3.Session(region_name='us-west-2')
    _mod._install_dry_run_guard(session, 'staging')
    athena_client = session.client('athena', region_name='us-east-1')
    database = 'adp_staging_fleet_rebalance'
    expected_query = _mod._BOOKED_SHARE_QUERY.format(database=database)
    wrong_wg = 'wrong-workgroup-name'
    with pytest.raises(ReadOnlyViolation, match='WorkGroup'):
        athena_client.start_query_execution(
            QueryString=expected_query,
            WorkGroup=wrong_wg,
            ExecutionParameters=["'demo-rental-carshare'", "'2026-01-01'"],
        )



# ── W11: roster row written as 'provisioning' before mint, 'live' after interval ─────────────

def test_w11_roster_row_written_provisioning_before_mint(monkeypatch):
    """W11: for an mqtt_direct vehicle, run() must write a roster row with state='provisioning'
    and mintedByRoster=True BEFORE calling provision_for_operator; then update to state='live'
    after put_interval succeeds. This ensures a failure after the mint leaves a trackable row.

    Changed in lane L cycle 2: run with FWE_LIVE_DRIVES_ENABLED=False (the only tier
    that mints; FWE-on mode writes rows without minting).

    The order is verified INSIDE the provision stub (not after the fact): when
    provision_for_operator is called, the put with sk==vehicleId and state='provisioning'
    must already be in writes_before_provision.

    A reorder mutant (put_item moved after provision_for_operator) must fail this test.
    Uses a depot fleet (not rental) so the test does not depend on RENTAL_IN_STEP1.
    """
    _require_mod()
    import vehicle_cert_provision as _vcp
    import _lib.record_coverage as _rc
    from simulation.live_tier import planner as _planner
    monkeypatch.setattr(_planner, 'FWE_LIVE_DRIVES_ENABLED', False, raising=False)

    writes: list = []   # captures puts and updates in order

    def _track_put(Item, **kw):
        writes.append(('put', Item.copy()))

    def _provision(session, vehicle_id, **kw):
        # Assert ORDER: when provision is called, the provisioning put must already exist
        prior_puts = [w[1] for w in writes if w[0] == 'put'
                      and w[1].get('sk') == vehicle_id
                      and w[1].get('state') == 'provisioning']
        assert prior_puts, (
            f'provision_for_operator called for {vehicle_id} but no prior put with '
            f"state='provisioning' exists — W11 order check inside provision stub"
        )
        return _minted_result(vehicle_id)

    def _update(Key, **kw):
        writes.append(('update', Key.copy(), kw.get('ExpressionAttributeValues', {})))

    plan_tbl = MagicMock()
    plan_tbl.query.return_value = {'Items': []}
    plan_tbl.get_item.return_value = {}
    plan_tbl.put_item.side_effect = _track_put
    plan_tbl.update_item.side_effect = _update

    fleet_vehicles = {
        'demo-lastmile-delivery': [
            {'vehicleId': 'VEH-W11-001', 'vin': 'W11VIN17CHARS001',
             'locationId': 'loc-0', 'fuelType': 'BEV', 'batteryCapacityKwh': 75.0,
             'fweProvisioned': False},
        ],
        'demo-rental-carshare': [], 'demo-field-service': [], 'demo-city-public': [],
    }
    monkeypatch.setattr(_mod, 'discover',     lambda s, st: fleet_vehicles, raising=False)
    monkeypatch.setattr(_vcp, 'provision_for_operator', _provision, raising=False)
    monkeypatch.setattr(_rc, 'put_interval',   lambda *a, **kw: None, raising=False)
    monkeypatch.setattr(_rc, 'read_intervals', lambda tbl, vid: [], raising=False)

    sm_mock = MagicMock()
    session_mock, ddb_res = _make_session_mock(plan_tbl)
    session_mock.client.return_value = sm_mock

    class _FakeSTS:
        def get_caller_identity(self):
            return {'Account': _REAL_ACCT}

    boto3_mock = MagicMock()
    boto3_mock.Session.return_value = session_mock
    boto3_mock.client.return_value = _FakeSTS()
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)

    _mod.run(['--size', '25', '--apply', '--stage', _STAGE, '--account-id', _REAL_ACCT])

    # The provisioning put must exist
    put_writes = [w[1] for w in writes if w[0] == 'put' and w[1].get('sk') == 'VEH-W11-001']
    assert put_writes, 'put_item for VEH-W11-001 must have been called — W11'
    first_put = put_writes[0]
    assert first_put.get('state') == 'provisioning', (
        f"first roster put must have state='provisioning'; got {first_put.get('state')!r} — W11"
    )
    assert first_put.get('mintedByRoster') is True, (
        f"provisioning row must have mintedByRoster=True; got {first_put.get('mintedByRoster')!r} — W11"
    )

    # After interval opens, state must be updated to 'live'
    update_writes = [w for w in writes if w[0] == 'update']
    assert update_writes, 'update_item must set state=live after interval opens — W11'
    live_updates = [w for w in update_writes if w[2].get(':live') == 'live']
    assert live_updates, (
        f"update_item must set state=live; updates seen: {update_writes!r} — W11"
    )

    # --- Case: provision succeeds but sm.tag_resource raises ---
    # The stored row must still report mintedByRoster=True even after the tag fails.
    writes2: list = []
    stored_items: dict = {}   # vehicleId → last put/updated Item

    def _track_put2(Item, **kw):
        writes2.append(('put', Item.copy()))
        stored_items[Item.get('sk')] = Item.copy()

    def _provision2(session, vehicle_id, **kw):
        # Order check still required
        prior_puts = [w[1] for w in writes2 if w[0] == 'put'
                      and w[1].get('sk') == vehicle_id
                      and w[1].get('state') == 'provisioning']
        assert prior_puts, (
            f'provision_for_operator called before provisioning put exists (tag-raises case) — W11'
        )
        return _minted_result(vehicle_id)

    def _update2(Key, UpdateExpression, ExpressionAttributeValues=None, **kw):
        sk = Key.get('sk')
        if ExpressionAttributeValues and sk:
            stored_items.setdefault(sk, {}).update(ExpressionAttributeValues)

    plan_tbl2 = MagicMock()
    plan_tbl2.query.return_value = {'Items': []}
    plan_tbl2.get_item.return_value = {}
    plan_tbl2.put_item.side_effect = _track_put2
    plan_tbl2.update_item.side_effect = _update2

    sm_raises = MagicMock()
    sm_raises.tag_resource.side_effect = RuntimeError('tagging failed — W11 case')

    session_mock2, ddb_res2 = _make_session_mock(plan_tbl2)
    session_mock2.client.return_value = sm_raises
    boto3_mock2 = MagicMock()
    boto3_mock2.Session.return_value = session_mock2
    boto3_mock2.client.return_value = _FakeSTS()
    monkeypatch.setattr(_mod, 'boto3', boto3_mock2, raising=False)
    monkeypatch.setattr(_vcp, 'provision_for_operator', _provision2, raising=False)

    # Review c3: the tag failure is reported per vehicle and the run exits 1.
    with pytest.raises(SystemExit) as ei:
        _mod.run(['--size', '25', '--apply', '--stage', _STAGE, '--account-id', _REAL_ACCT])
    assert ei.value.code == 1

    # Even though tag_resource raised, the put row must exist with mintedByRoster=True
    row = stored_items.get('VEH-W11-001', {})
    assert row, 'put_item must have been called before tag_resource raised — W11'
    minted_val = row.get('mintedByRoster')
    assert minted_val is True, (
        f'stored row must have mintedByRoster=True even after tag_resource raises; '
        f'got {minted_val!r} — W11'
    )



# ── L2: RENTAL_IN_STEP1=False (module default) skips rental entirely ──────────

def test_rental_out_of_step1_with_shares(monkeypatch):
    """L2: with RENTAL_IN_STEP1=False (module default) booked_share is never called
    and rental receives zero intervals/roster-rows even when shares are available.
    Fails on current code: booked_share IS called and rental vehicles ARE minted.
    """
    _require_mod()
    import _lib.record_coverage as _rc
    import vehicle_cert_provision as _vcp

    fleet_vehicles, _ = _fleet_fixture()

    booked_share_calls: list = []

    def _track_share(s, st, **kw):
        booked_share_calls.append(1)
        return {'loc-any': 0.1}

    opened: list = []
    monkeypatch.setattr(_rc, 'put_interval',
                        lambda *a, **kw: opened.append(kw.get('vehicle_id')),
                        raising=False)
    monkeypatch.setattr(_mod, 'booked_share', _track_share, raising=False)
    monkeypatch.setattr(_vcp, 'provision_for_operator', lambda s, **kw: _minted_result(kw['vehicle_id']), raising=False)

    plan_tbl = _make_plan_tbl_mock()
    session_mock, _ = _make_session_mock(plan_tbl)
    session_mock.client.return_value = MagicMock()
    plan_tbl.put_item.return_value = {}
    plan_tbl.query.return_value = {'Items': []}

    class _FakeSTS:
        def get_caller_identity(self):
            return {'Account': _REAL_ACCT}

    boto3_mock = MagicMock()
    boto3_mock.Session.return_value = session_mock
    boto3_mock.client.return_value = _FakeSTS()
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)

    _mod.run(['--size', '25', '--apply', '--stage', _STAGE, '--account-id', _REAL_ACCT])

    # booked_share must NOT be called when RENTAL_IN_STEP1=False
    assert booked_share_calls == [], (
        f'booked_share must not be called when RENTAL_IN_STEP1=False; '
        f'called {len(booked_share_calls)} time(s) — L2'
    )
    # No rental vehicle must receive a live interval
    rental_vids = {v['vehicleId'] for v in fleet_vehicles.get('demo-rental-carshare', [])}
    for vid in opened:
        assert vid not in rental_vids, (
            f'rental vehicle {vid} must not receive a live interval '
            f'when RENTAL_IN_STEP1=False — L2'
        )



# ── L1: _execute_removal reads locationId from roster_entry, not enrollment ───

def test_l1_execute_removal_reads_location_from_roster_not_enrollment(monkeypatch):
    """L1: _execute_removal must read locationId from roster_entry, never from
    fleet-enrollment. Real enrollment rows (enrollment_item() shape) have no locationId.
    Fails on current code: reads from enrollment → raises RuntimeError for missing locationId.
    Passes after fix: reads from roster_entry which carries locationId stored by run().
    """
    _require_mod()
    from simulation.live_tier import plan_store as _ps
    import _lib.record_coverage as _rc
    import vehicle_iot_teardown as _iot_td

    # Review c3: planned SoC evidence (the 50 % placeholder is gone).
    monkeypatch.setattr(_ps, 'query_items', lambda tbl, date: [{'vehicleId': 'VEH-L1-001',
                        'sk': 'VEH-L1-001#001', 'kind': 'drive', 'startSocPct': 30.0}],
                        raising=False)
    monkeypatch.setattr(_rc, 'close_interval', lambda *a, **kw: None, raising=False)
    # Review c3: removal acts on the vehicle's own open live interval (real
    # coverageKey shape); without one there is nothing to close out.
    monkeypatch.setattr(_rc, 'read_intervals', lambda tbl, vid: [{'vehicleId': vid,
                        'coverageKey': 'live#2026-10-01', 'fromDate': '2026-10-01'}],
                        raising=False)
    monkeypatch.setattr(_iot_td, 'remove_vehicle_credentials',
                        lambda *a, **kw: None, raising=False)

    captured: list = []
    try:
        from simulation.live_tier import charging_session_writer as _cw
        monkeypatch.setattr(_cw, 'build_session',
                            lambda **kw: captured.append(kw) or kw, raising=False)
        monkeypatch.setattr(_cw, 'write_session', lambda tbl, s: None, raising=False)
    except Exception:
        pytest.skip('charging_session_writer not importable')

    def _table(name):
        t = MagicMock()
        if 'fleet-enrollment' in name:
            # Real shape: enrollment_item() has no locationId
            t.get_item.return_value = {'Item': enrollment_item(
                'demo-lastmile-delivery', 'VEH-L1-001')}
        elif 'fleet-locations' in name:
            t.get_item.return_value = {'Item': {
                'fleetId': 'demo-lastmile-delivery',
                'locationId': 'loc-depot-L1',
                'latitude': 37.5, 'longitude': -122.2}}
        else:
            t.query.return_value = {'Items': []}
            t.get_item.return_value = {}
        return t

    ddb_mock = MagicMock()
    ddb_mock.Table.side_effect = _table
    session_mock = MagicMock()
    session_mock.client.return_value = MagicMock()
    session_mock.resource.return_value = ddb_mock

    # roster_entry carries locationId (stored by the fixed run())
    roster_entry = {
        'vin': 'L1VIN17CHARS00001', 'fleetId': 'demo-lastmile-delivery',
        'addedAt': '2026-10-01', 'mintedByRoster': True,
        'batteryCapacityKwh': 75.0,
        'locationId': 'loc-depot-L1',   # stored by fixed run(); absent on old code
        'fuelType': 'BEV',
    }
    # Must NOT raise RuntimeError — old code reads from enrollment (no locationId) and raises
    _mod._execute_removal(
        session_mock, 'staging', 'VEH-L1-001', roster_entry, '2026-10-04',
        MagicMock(), ddb_mock,
    )
    assert captured, 'build_session must have been called after the fix — L1'



# ── L3: already_has_certificate keeps row; second run is a no-op ─────────────

def test_l3_already_has_cert_keeps_row_and_no_second_interval(monkeypatch):
    """L3: on ProvisionError 'already_has_certificate', run() must:
    - keep the provisional roster row (never call delete_item for it)
    - update it to mintedByRoster=False, state='live' after put_interval
    - NOT call tag_resource (not minted by roster)
    A second run() with the row present in existing_roster must be a no-op
    (no second put_interval call, no OverlapError).
    Fails on current code: delete_item IS called and no update sets mintedByRoster=False.

    Changed in lane L cycle 2: run with FWE_LIVE_DRIVES_ENABLED=False (the only tier
    that mints; already_has_certificate only arises when minting is attempted).
    """
    _require_mod()
    import vehicle_cert_provision as _vcp
    from vehicle_cert_provision import ProvisionError
    import _lib.record_coverage as _rc
    from simulation.live_tier import planner as _planner
    monkeypatch.setattr(_planner, 'FWE_LIVE_DRIVES_ENABLED', False, raising=False)

    fleet_vehicles = {
        'demo-lastmile-delivery': [
            {'vehicleId': 'VEH-L3-001', 'vin': 'L3VIN17CHARS0001',
             'locationId': 'loc-0', 'fuelType': 'BEV', 'batteryCapacityKwh': 75.0,
             'fweProvisioned': False},
        ],
        'demo-rental-carshare': [], 'demo-field-service': [], 'demo-city-public': [],
    }

    def _provision_already_has(session, **kw):
        raise ProvisionError(409, 'already_has_certificate',
                             'This vehicle already has an IoT certificate.')

    monkeypatch.setattr(_mod, 'discover', lambda s, st: fleet_vehicles, raising=False)
    monkeypatch.setattr(_vcp, 'provision_for_operator', _provision_already_has, raising=False)

    sm_mock = MagicMock()
    put_items: list = []
    delete_keys: list = []
    update_calls: list = []
    interval_calls: list = []

    plan_tbl = MagicMock()
    plan_tbl.get_item.return_value = {}
    plan_tbl.query.return_value = {'Items': []}
    plan_tbl.put_item.side_effect = lambda Item, **kw: put_items.append(Item.copy())
    plan_tbl.delete_item.side_effect = lambda Key, **kw: delete_keys.append(Key.copy())
    plan_tbl.update_item.side_effect = lambda Key, **kw: update_calls.append(
        (Key.copy(), kw.get('ExpressionAttributeValues', {})))

    monkeypatch.setattr(_rc, 'read_intervals', lambda tbl, vid: [], raising=False)
    monkeypatch.setattr(_rc, 'put_interval',
                        lambda *a, **kw: interval_calls.append(kw.get('vehicle_id')),
                        raising=False)

    session_mock, ddb_res = _make_session_mock(plan_tbl)
    session_mock.client.return_value = sm_mock

    class _FakeSTS:
        def get_caller_identity(self):
            return {'Account': _REAL_ACCT}

    boto3_mock = MagicMock()
    boto3_mock.Session.return_value = session_mock
    boto3_mock.client.return_value = _FakeSTS()
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)

    _mod.run(['--size', '25', '--apply', '--stage', _STAGE, '--account-id', _REAL_ACCT])

    # Row must NOT be deleted
    assert not any(k.get('sk') == 'VEH-L3-001' for k in delete_keys), (
        'already_has_certificate: delete_item must NOT be called for VEH-L3-001 — L3'
    )
    # Row must have been put
    vehicle_puts = [p for p in put_items if p.get('sk') == 'VEH-L3-001']
    assert vehicle_puts, 'put_item for VEH-L3-001 must be called — L3'

    # After interval opens, update must set mintedByRoster=False and state='live'
    vehicle_updates = [(k, vals) for k, vals in update_calls if k.get('sk') == 'VEH-L3-001']
    assert vehicle_updates, 'update_item must be called for VEH-L3-001 after interval — L3'
    last_vals = vehicle_updates[-1][1]
    assert False in last_vals.values(), (
        f'update must set mintedByRoster=False; ExpressionAttributeValues={last_vals!r} — L3'
    )
    assert 'live' in last_vals.values(), (
        f'update must set state=live; ExpressionAttributeValues={last_vals!r} — L3'
    )

    # Must NOT tag the secret
    assert sm_mock.tag_resource.call_count == 0, (
        f'already_has_certificate: tag_resource must NOT be called; '
        f'called {sm_mock.tag_resource.call_count} times — L3'
    )

    # --- Second run: vehicle row is live in existing_roster → no-op ---
    stored_row = {'planDate': 'roster', 'sk': 'VEH-L3-001', 'vehicleId': 'VEH-L3-001',
                  'state': 'live', 'mintedByRoster': False}
    plan_tbl.query.return_value = {'Items': [stored_row]}
    interval_calls.clear()
    put_items.clear()
    delete_keys.clear()
    update_calls.clear()

    _mod.run(['--size', '25', '--apply', '--stage', _STAGE, '--account-id', _REAL_ACCT])

    assert 'VEH-L3-001' not in interval_calls, (
        'second run with live row must not open a second interval — L3'
    )
    assert not any(p.get('sk') == 'VEH-L3-001' for p in put_items), (
        'second run must not call put_item for VEH-L3-001 again — L3'
    )



# ── L4: non-already_has_certificate ProvisionError is handled gracefully ─────

def test_l4_other_provision_error_deletes_row_continues_exits_nonzero(monkeypatch, capsys):
    """L4: when provision_for_operator raises ProvisionError with reason != 'already_has_certificate'
    (e.g. the real _refuse('not_onboard')), run() must:
    - delete the provisional roster row for that vehicle
    - print '[!] <vehicleId> refused: <reason>'
    - continue processing remaining vehicles (not abort)
    - exit non-zero at the end of the run
    A roster row with state='provisioning' at run-start is treated as not-yet-added
    (the add path runs again for it, not skipped via existing_roster).
    Fails on current code: the ProvisionError is re-raised and aborts the run.

    Changed in lane L cycle 2: run with FWE_LIVE_DRIVES_ENABLED=False (the only tier
    that mints; ProvisionError only arises when minting is attempted).
    """
    _require_mod()
    import vehicle_cert_provision as _vcp
    from vehicle_cert_provision import ProvisionError
    import _lib.record_coverage as _rc
    from simulation.live_tier import planner as _planner
    monkeypatch.setattr(_planner, 'FWE_LIVE_DRIVES_ENABLED', False, raising=False)

    fleet_vehicles = {
        'demo-lastmile-delivery': [
            # first vehicle: refused (not_onboard)
            {'vehicleId': 'VEH-L4-REFUSE', 'vin': 'L4VIN17CHARS001',
             'locationId': 'loc-0', 'fuelType': 'BEV', 'batteryCapacityKwh': 75.0,
             'fweProvisioned': False},
            # second vehicle: succeeds — must still be processed after the refusal
            {'vehicleId': 'VEH-L4-OK', 'vin': 'L4VIN17CHARS002',
             'locationId': 'loc-0', 'fuelType': 'BEV', 'batteryCapacityKwh': 75.0,
             'fweProvisioned': False},
        ],
        'demo-rental-carshare': [], 'demo-field-service': [], 'demo-city-public': [],
    }

    def _provision(session, vehicle_id, **kw):
        if vehicle_id == 'VEH-L4-REFUSE':
            # Use the real _refuse-shaped exception (_refuse(409, 'not_onboard', ...))
            raise ProvisionError(409, 'not_onboard',
                                 'Vehicle is not onboard; cannot provision certificate.')
        # VEH-L4-OK: succeeds silently
        return _minted_result(vehicle_id)

    monkeypatch.setattr(_mod, 'discover', lambda s, st: fleet_vehicles, raising=False)
    monkeypatch.setattr(_vcp, 'provision_for_operator', _provision, raising=False)

    sm_mock = MagicMock()
    put_items: list = []
    delete_keys: list = []
    interval_calls: list = []

    plan_tbl = MagicMock()
    plan_tbl.get_item.return_value = {}
    plan_tbl.query.return_value = {'Items': []}
    plan_tbl.put_item.side_effect = lambda Item, **kw: put_items.append(Item.copy())
    plan_tbl.delete_item.side_effect = lambda Key, **kw: delete_keys.append(Key.copy())
    plan_tbl.update_item.return_value = {}

    monkeypatch.setattr(_rc, 'read_intervals', lambda tbl, vid: [], raising=False)
    monkeypatch.setattr(_rc, 'put_interval',
                        lambda *a, **kw: interval_calls.append(kw.get('vehicle_id')),
                        raising=False)

    session_mock, ddb_res = _make_session_mock(plan_tbl)
    session_mock.client.return_value = sm_mock

    class _FakeSTS:
        def get_caller_identity(self):
            return {'Account': _REAL_ACCT}

    boto3_mock = MagicMock()
    boto3_mock.Session.return_value = session_mock
    boto3_mock.client.return_value = _FakeSTS()
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)

    # Review c3 (F6): a refusal is reported and the next ranked vehicle takes the slot;
    # it is not a failure of the run, so a standing refusal no longer pins exit 1.
    _mod.run(['--size', '25', '--apply', '--stage', _STAGE, '--account-id', _REAL_ACCT])

    # Refused vehicle: provisional row must be deleted
    assert any(k.get('sk') == 'VEH-L4-REFUSE' for k in delete_keys), (
        'refused vehicle provisional row must be deleted — L4'
    )

    # '[!] <vehicleId> refused: <reason>' must be printed
    out = capsys.readouterr().out
    assert '[!] VEH-L4-REFUSE refused: not_onboard' in out, (
        f'must print [!] VEH-L4-REFUSE refused: not_onboard; got: {out!r} — L4'
    )

    # The OK vehicle must still be processed (interval opened)
    assert 'VEH-L4-OK' in interval_calls, (
        'VEH-L4-OK must still get an interval after the refusal — L4'
    )

    # --- state='provisioning' row is treated as not-yet-added on re-run ---
    # Set up the "stuck provisioning" row left by a prior crash
    provisioning_row = {'planDate': 'roster', 'sk': 'VEH-L4-PROV', 'vehicleId': 'VEH-L4-PROV',
                        'state': 'provisioning', 'mintedByRoster': True}
    fleet_vehicles2 = {
        'demo-lastmile-delivery': [
            {'vehicleId': 'VEH-L4-PROV', 'vin': 'L4VIN17CHARS003',
             'locationId': 'loc-0', 'fuelType': 'BEV', 'batteryCapacityKwh': 75.0,
             'fweProvisioned': False},
        ],
        'demo-rental-carshare': [], 'demo-field-service': [], 'demo-city-public': [],
    }
    monkeypatch.setattr(_mod, 'discover', lambda s, st: fleet_vehicles2, raising=False)

    succeeded: list = []

    def _provision_ok(session, vehicle_id, **kw):
        succeeded.append(vehicle_id)
        return _minted_result(vehicle_id)

    monkeypatch.setattr(_vcp, 'provision_for_operator', _provision_ok, raising=False)

    plan_tbl2 = MagicMock()
    plan_tbl2.get_item.return_value = {}
    plan_tbl2.query.return_value = {'Items': [provisioning_row]}  # stuck row present
    plan_tbl2.put_item.return_value = {}
    plan_tbl2.update_item.return_value = {}
    plan_tbl2.delete_item.return_value = {}

    session_mock2, ddb_res2 = _make_session_mock(plan_tbl2)
    session_mock2.client.return_value = MagicMock()
    boto3_mock2 = MagicMock()
    boto3_mock2.Session.return_value = session_mock2
    boto3_mock2.client.return_value = _FakeSTS()
    monkeypatch.setattr(_mod, 'boto3', boto3_mock2, raising=False)
    monkeypatch.setattr(_rc, 'put_interval', lambda *a, **kw: None, raising=False)

    _mod.run(['--size', '25', '--apply', '--stage', _STAGE, '--account-id', _REAL_ACCT])

    assert 'VEH-L4-PROV' in succeeded, (
        'state=provisioning row must be treated as not-yet-added; add path must run again — L4'
    )



# ── L5/S-N2: closing session never discharges; non-EV skipped ────────────────

def test_l5_closing_session_never_discharges_over_200_vehicle_ids(monkeypatch):
    """L5/X2 property: over 200 vehicle ids with a depot_session plan item, no written
    closing session must have soc_after < soc_before or kwh <= 0.
    Current code writes soc_after=target (independent draw from day_start_soc(vid, addedAt))
    into a session even when soc_before (depot_session socAfterPct = day_start_soc(vid,
    removal_date)) >= target, producing a discharge with kwh=0 and soc_after < soc_before."""
    _require_mod()
    from simulation.live_tier import planner as _planner
    from simulation.live_tier import plan_store as _ps
    import _lib.record_coverage as _rc

    monkeypatch.setattr(_rc, 'close_interval', lambda *a, **kw: None, raising=False)

    try:
        from simulation.live_tier import charging_session_writer as _cw
    except Exception:
        pytest.skip('charging_session_writer not importable')

    import vehicle_iot_teardown as _iot_td
    monkeypatch.setattr(_iot_td, 'remove_vehicle_credentials', lambda *a, **kw: None, raising=False)

    ADDED_AT = '2026-10-13'
    REMOVAL_DATE = '2026-10-20'  # last_live = 2026-10-19
    # Review c3: removal writes a closing session only for the vehicle's own open live
    # interval (real coverageKey shape); without one the property below held vacuously.
    monkeypatch.setattr(_rc, 'read_intervals', lambda tbl, vid, _a=ADDED_AT: [{'vehicleId': vid,
                        'coverageKey': f'live#{_a}', 'fromDate': _a}], raising=False)

    violations = []
    written = 0
    for i in range(200):
        vid = f'VEH-L5-{i:03d}'
        # Simulate the depot_session the planner writes on last_live:
        # socAfterPct is day_start_soc(vid, removal_date) — an independent draw from target.
        depot_soc = _planner.day_start_soc(vid, REMOVAL_DATE)

        captured = []
        monkeypatch.setattr(_cw, 'build_session', lambda **kw: captured.append(kw) or kw, raising=False)
        monkeypatch.setattr(_cw, 'write_session', lambda tbl, s: None, raising=False)
        monkeypatch.setattr(_ps, 'query_items',
                            lambda tbl, date, _vid=vid, _ds=depot_soc: [
                                {'vehicleId': _vid, 'sk': f'{_vid}#001',
                                 'kind': 'depot_session', 'socAfterPct': _ds}],
                            raising=False)

        def _table(name):
            t = MagicMock()
            if 'fleet-locations' in name:
                t.get_item.return_value = {'Item': {
                    'fleetId': 'demo-depot-fleet', 'locationId': 'loc-depot',
                    'latitude': 37.7, 'longitude': -122.4}}
            else:
                t.get_item.return_value = {}
                t.query.return_value = {'Items': []}
            return t

        ddb_mock = MagicMock()
        ddb_mock.Table.side_effect = _table
        session_mock = MagicMock()
        session_mock.client.return_value = MagicMock()
        session_mock.resource.return_value = ddb_mock

        roster_entry = {
            'vin': f'W5VIN17CHARS{i:04d}', 'fleetId': 'demo-depot-fleet',
            'addedAt': ADDED_AT, 'mintedByRoster': False,
            'batteryCapacityKwh': 75.0, 'locationId': 'loc-depot',
            'fuelType': 'BEV',
        }
        _mod._execute_removal(session_mock, 'staging', vid, roster_entry, REMOVAL_DATE,
                              MagicMock(), ddb_mock)
        written += len(captured)
        for sess in captured:
            sb = sess.get('soc_before', 0.0)
            sa = sess.get('soc_after', 0.0)
            kw = sess.get('kwh', 0.0)
            if sa < sb or kw <= 0:
                violations.append(
                    f'{vid}: soc_before={sb:.2f} soc_after={sa:.2f} kwh={kw:.3f}')

    assert written >= 50, f'control: only {written} of 200 removals wrote a session (expected about half)'
    assert not violations, (
        f'L5/X2: {len(violations)} closing sessions discharge the battery or have kwh<=0:\n'
        + '\n'.join(violations[:5]))


def test_sn2_non_ev_writes_no_closing_session(monkeypatch):
    """S-N2: a roster entry with fuelType='gasoline' must produce no closing depot session.
    Current code ignores fuelType and always writes a charging session."""
    _require_mod()
    from simulation.live_tier import plan_store as _ps
    import _lib.record_coverage as _rc

    monkeypatch.setattr(_rc, 'close_interval', lambda *a, **kw: None, raising=False)
    # Review c3: planned SoC evidence and an open interval, so only fuelType decides.
    monkeypatch.setattr(_ps, 'query_items', lambda tbl, date: [{'vehicleId': 'VEH-GAS-001',
                        'sk': 'VEH-GAS-001#001', 'kind': 'drive', 'startSocPct': 30.0}],
                        raising=False)
    monkeypatch.setattr(_rc, 'read_intervals', lambda tbl, vid: [{'vehicleId': vid,
                        'coverageKey': 'live#2026-10-13', 'fromDate': '2026-10-13'}],
                        raising=False)

    try:
        from simulation.live_tier import charging_session_writer as _cw
    except Exception:
        pytest.skip('charging_session_writer not importable')

    called = []
    monkeypatch.setattr(_cw, 'build_session', lambda **kw: called.append(kw) or kw, raising=False)
    monkeypatch.setattr(_cw, 'write_session', lambda tbl, s: None, raising=False)

    import vehicle_iot_teardown as _iot_td
    monkeypatch.setattr(_iot_td, 'remove_vehicle_credentials', lambda *a, **kw: None, raising=False)

    def _table(name):
        t = MagicMock()
        if 'fleet-locations' in name:
            t.get_item.return_value = {'Item': {
                'fleetId': 'demo-depot-fleet', 'locationId': 'loc-depot',
                'latitude': 37.7, 'longitude': -122.4}}
        else:
            t.get_item.return_value = {}
            t.query.return_value = {'Items': []}
        return t

    ddb_mock = MagicMock()
    ddb_mock.Table.side_effect = _table
    session_mock = MagicMock()
    session_mock.client.return_value = MagicMock()
    session_mock.resource.return_value = ddb_mock

    roster_entry = {
        'vin': 'GASVEH17CHARS001', 'fleetId': 'demo-depot-fleet',
        'addedAt': '2026-10-13', 'mintedByRoster': False,
        'batteryCapacityKwh': 0.0, 'locationId': 'loc-depot',
        'fuelType': 'gasoline',
    }
    _mod._execute_removal(session_mock, 'staging', 'VEH-GAS-001', roster_entry, '2026-10-20',
                          MagicMock(), ddb_mock)
    assert not called, f'S-N2: closing session written for non-EV vehicle (fuelType=gasoline): {called}'
    # control: the same removal for an EV writes the session, so the test can fail
    _mod._execute_removal(session_mock, 'staging', 'VEH-GAS-001',
                          dict(roster_entry, fuelType='electric', batteryCapacityKwh=75.0),
                          '2026-10-20', MagicMock(), ddb_mock)
    assert len(called) == 1, 'control: an EV with planned SoC must get a closing session'



# ── N1: removal re-runnability after partial failure ──────────────────────────

def test_n1_removal_reruns_after_retire_failure(monkeypatch):
    """N1: if remove_vehicle_credentials raises on run 1, run 2 must converge.
    Fix: skip close_interval when the live interval for addedAt already has untilDate.
    Current code re-calls close_interval on run 2, which raises because untilDate is set."""
    _require_mod()
    import _lib.record_coverage as _rc
    import vehicle_iot_teardown as _iot_td
    from simulation.live_tier import planner as _planner
    # FWE drives off: the FWE-off tier retires the certificate it minted (C-N3(b)).
    monkeypatch.setattr(_planner, 'FWE_LIVE_DRIVES_ENABLED', False, raising=False)
    from simulation.live_tier import plan_store as _ps

    VID = 'VEH-N1-001'
    ADDED_AT = '2026-10-13'
    REMOVAL = '2026-10-20'

    # Stateful coverage fake in the REAL record-coverage item shape: the source
    # lives only in the sort key coverageKey "<source>#<fromDate>" (no 'source'
    # attribute; _lib/record_coverage.py module docstring). Review c2 architect
    # check: a fake carrying 'source' let a fix that reads r['source'] pass.
    intervals: list = [{'vehicleId': VID, 'coverageKey': f'live#{ADDED_AT}', 'fromDate': ADDED_AT,
                        'writer': 'live_tier_roster', 'writerVersion': '1'}]
    close_calls: list = []

    def fake_read_intervals(tbl, vid):
        return [dict(r) for r in intervals if r.get('vehicleId') == vid]

    def fake_close_interval(tbl, *, vehicle_id, source, from_date, until_date,
                            writer, writer_version, **kw):
        row = next((r for r in intervals
                    if r['vehicleId'] == vehicle_id
                    and r['coverageKey'] == f'{source}#{from_date}'), None)
        if row is None:
            raise RuntimeError(f'interval not found: {vehicle_id}/{from_date}')
        if 'untilDate' in row:
            raise Exception('ConditionalCheckFailedException: condition not satisfied')
        row['untilDate'] = until_date
        close_calls.append((vehicle_id, from_date, until_date))

    monkeypatch.setattr(_rc, 'read_intervals', fake_read_intervals, raising=False)
    monkeypatch.setattr(_rc, 'close_interval', fake_close_interval, raising=False)
    monkeypatch.setattr(_ps, 'query_items', lambda tbl, date: [], raising=False)

    # Stateful roster fake
    roster_items: dict = {VID: {'planDate': 'roster', 'sk': VID}}
    plan_tbl = MagicMock()
    plan_tbl.delete_item.side_effect = lambda Key=None, **kw: roster_items.pop(
        (Key or kw).get('sk', ''), None)

    # retire: raises on first call, succeeds on second
    retire_calls: list = []

    def fake_retire(iot, sm, cert_tbl, *, stage, vehicle_id, vin=None, **kw):
        retire_calls.append(vehicle_id)
        if len(retire_calls) == 1:
            raise RuntimeError('CredentialsNotOwned: test-induced failure')

    monkeypatch.setattr(_iot_td, 'remove_vehicle_credentials', fake_retire, raising=False)

    ddb_mock = MagicMock()
    other = MagicMock(**{'get_item.return_value': {}, 'query.return_value': {'Items': []}})
    # The roster's certificate row (its id is the evidence, review c4 C1); the real
    # teardown deletes it last, so a failed teardown leaves it for the re-run.
    certs = MagicMock(**{'get_item.return_value': {'Item': {
        'vehicleId': VID, 'certificateId': f'cid-{VID}'}}})
    ddb_mock.Table.side_effect = lambda name: certs if 'vehicle-certificates' in name else other
    session_mock = MagicMock()
    session_mock.client.return_value = MagicMock()
    session_mock.resource.return_value = ddb_mock

    roster_entry = {
        'vin': 'W5VIN17CHARSN1001', 'fleetId': 'demo-depot-fleet',
        'addedAt': ADDED_AT, 'mintedByRoster': True, 'mintedCertificateId': f'cid-{VID}',
        'batteryCapacityKwh': 75.0, 'locationId': '',
        'fuelType': 'gasoline',  # skip closing_depot_session (_is_ev == False)
    }

    # Run 1: close_interval succeeds; retire raises
    with pytest.raises((RuntimeError, Exception), match='CredentialsNotOwned'):
        _mod._execute_removal(session_mock, 'staging', VID, roster_entry,
                              REMOVAL, plan_tbl, ddb_mock)

    assert len(close_calls) == 1, 'close_interval must fire once in run 1'
    assert intervals[0].get('untilDate') == REMOVAL
    assert len(retire_calls) == 1
    assert VID in roster_items, 'roster row must survive run-1 failure'

    # Run 2: must skip close (already closed), retire once more, delete row
    _mod._execute_removal(session_mock, 'staging', VID, roster_entry,
                          REMOVAL, plan_tbl, ddb_mock)

    assert len(close_calls) == 1, 'close_interval must NOT be called again on run 2'
    assert len(retire_calls) == 2, 'retire must be called exactly once more on run 2'
    assert VID not in roster_items, 'roster row must be deleted after run 2'



# ── Review c2 resume tests: superseded in review c3 by test_live_tier_roster_resume.py,
# which runs the same crash-then-resume properties on moto tables with the real key
# schemas and the real certificate row (the dict fake here had no certificate table,
# so it could not express a certificate that predates the roster).

def test_n1_one_failed_removal_does_not_stop_the_others(monkeypatch, capsys):
    """N1: run() catches a removal failure per vehicle, reports it, removes the
    remaining vehicles, and exits non-zero at the end (mutant X-removal-not-caught
    survived: the N1 test called _execute_removal directly, never through run())."""
    _require_mod()
    import vehicle_cert_provision as _vcp
    fleet_vehicles = {'demo-lastmile-delivery': [], 'demo-rental-carshare': [],
                      'demo-field-service': [], 'demo-city-public': []}
    monkeypatch.setattr(_mod, 'discover', lambda s, st: fleet_vehicles, raising=False)
    monkeypatch.setattr(_vcp, 'provision_for_operator', lambda session, **kw: _minted_result(kw['vehicle_id']), raising=False)
    attempted = []

    def _remove(session, stage, vid, *a, **kw):
        attempted.append(vid)
        if vid == 'VEH-RM-BOOM':
            raise RuntimeError('CredentialsNotOwned: simulated')

    monkeypatch.setattr(_mod, '_execute_removal', _remove, raising=False)
    plan_tbl = _make_plan_tbl_mock()
    plan_tbl.query.return_value = {'Items': [
        {'planDate': 'roster', 'sk': v, 'vehicleId': v, 'fleetId': 'demo-lastmile-delivery',
         'mode': 'mqtt_direct', 'mintedByRoster': True, 'state': 'live'}
        for v in ('VEH-RM-BOOM', 'VEH-RM-OK')]}
    session_mock, _ddb = _make_session_mock(plan_tbl)
    session_mock.client.return_value = MagicMock()
    sts = MagicMock()
    sts.get_caller_identity.return_value = {'Account': _REAL_ACCT}
    boto3_mock = MagicMock()
    boto3_mock.Session.return_value = session_mock
    boto3_mock.client.return_value = sts
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)

    with pytest.raises(SystemExit) as ei:
        _mod.run(['--size', '25', '--apply', '--stage', _STAGE, '--account-id', _REAL_ACCT])
    assert ei.value.code == 1
    assert sorted(attempted) == ['VEH-RM-BOOM', 'VEH-RM-OK'], attempted
    assert '[!] VEH-RM-BOOM: RuntimeError' in capsys.readouterr().out
