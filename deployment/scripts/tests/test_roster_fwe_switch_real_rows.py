"""Lane L cycle 2 (task 5.3): the FleetWise switch on rows shaped like the 18 live cars,
and the campaigns read failing closed.

The 18 live cars were added by the pre-5.3 roster as mqtt_direct, with certificates the
roster minted (mintedByRoster True, mintedCertificateId equal to the certificate row's
id), so discover() reports fweProvisioned False for every one of them (build-facts
Fact 4). These tests build those rows the way production did: a first run with FWE
drives off mints them; the next run, with FWE drives on, must switch them in place.

Real moto tables (the World harness in test_live_tier_roster_resume.py); the stubs are
the key-delivery writer, the IoT teardown and Secrets Manager tagging, as there.
"""
from __future__ import annotations

import os
import sys

import pytest

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
_TESTS = os.path.dirname(os.path.abspath(__file__))
if _TESTS not in sys.path:
    sys.path.insert(0, _TESTS)

import live_tier_roster as _mod  # noqa: E402
import test_live_tier_roster_resume as _h  # noqa: E402
from test_live_tier_roster_resume import _isolated, _no_dnd_recalls, world  # noqa: E402,F401

D0, D1, FLEET = _h.D0, _h.D1, _h.FLEET
D2 = _h.D2


def _flag(monkeypatch, on):
    from simulation.live_tier import planner as _planner
    monkeypatch.setattr(_planner, 'FWE_LIVE_DRIVES_ENABLED', on)


def _dry_run(date):
    try:
        _mod.run(['--date', date])
    except SystemExit as exc:
        return exc.code
    return 0


@pytest.fixture
def minted_live(world, monkeypatch):
    """Two cars on the roster exactly as the pre-5.3 tier left them (FWE drives off):
    mqtt_direct, live, certificates the roster minted and recorded."""
    _flag(monkeypatch, False)
    world.add_vehicle('VEH-A')
    world.add_vehicle('VEH-B')
    assert world.run(D0) == 0
    rows = world.roster()
    assert sorted(rows) == ['VEH-A', 'VEH-B'], rows
    for vid, r in rows.items():
        assert (r['mode'], r['state'], r['mintedByRoster']) == ('mqtt_direct', 'live', True), r
        cert = world.certs.get_item(Key={'vehicleId': vid})['Item']
        assert r['mintedCertificateId'] == cert['certificateId'], (r, cert)
    assert sorted(world.minted) == ['VEH-A', 'VEH-B']
    from live_tier_roster import discover
    found = {v['vehicleId']: v for vl in discover(_h.boto3.Session(region_name='us-west-2'),
                                                  _h.STAGE).values() for v in vl}
    assert {vid: v['fweProvisioned'] for vid, v in found.items()} == {
        'VEH-A': False, 'VEH-B': False}, 'the real rows: fweProvisioned is False'
    _flag(monkeypatch, True)
    return rows


def test_roster_minted_live_cars_switch_to_fwe_in_place(world, minted_live, capsys):
    code = world.run(D1)
    out = capsys.readouterr().out
    assert code == 0, out
    rows = world.roster()
    assert sorted(rows) == sorted(minted_live), f'both cars stay on the roster: {out}'
    for vid, before in minted_live.items():
        after = rows[vid]
        assert after['mode'] == 'fwe', after
        assert after['state'] == 'live', after
        # Only the mode changed: the roster's record of the certificate it minted stays.
        assert after['mintedByRoster'] is True, after
        assert after['mintedCertificateId'] == before['mintedCertificateId'], after
        assert after['addedAt'] == before['addedAt'] == D0, after
        ivs = world.intervals(vid)
        assert [(i['coverageKey'], 'untilDate' in i) for i in ivs] == [(f'live#{D0}', False)], ivs
    assert sorted(world.minted) == ['VEH-A', 'VEH-B'], 'no second certificate'
    assert world.retired == [], 'no certificate retired by the switch'


def test_dry_run_previews_fwe_for_roster_minted_cars(world, minted_live, capsys):
    capsys.readouterr()
    assert _dry_run(D1) == 0
    out = capsys.readouterr().out
    assert '  VEH-A mode=fwe' in out and '  VEH-B mode=fwe' in out, out
    assert 'mode=mqtt_direct' not in out, out
    assert world.roster()['VEH-A']['mode'] == 'mqtt_direct', 'the dry run wrote nothing'


def test_new_car_without_a_certificate_is_refused_not_added_mqtt_direct(world, monkeypatch, capsys):
    _flag(monkeypatch, True)
    world.add_vehicle('VEH-N')                     # no certificate row
    assert world.run(D0) == 0
    out = capsys.readouterr().out
    assert 'VEH-N skipped: no FWE certificate' in out, out
    assert 'VEH-N' not in world.roster(), world.roster()
    assert world.minted == [], 'the FleetWise-only tier mints nothing'


def test_campaigns_table_unreadable_keeps_live_cars_and_refuses_new_ones(world, minted_live,
                                                                         capsys):
    world.add_vehicle('VEH-N', cert=True)          # would be eligible if A3 could run
    world.mp.setattr(_mod, 'SIZE_SPLIT', {25: {'demo-rental-carshare': 0, FLEET: 3,
                                               'demo-field-service': 0,
                                               'demo-city-public': 0}})
    world.campaigns.delete()                       # the read now fails for every car
    capsys.readouterr()
    code = world.run(D1)
    out = capsys.readouterr().out
    rows = world.roster()
    assert sorted(rows) == ['VEH-A', 'VEH-B'], ('A4: live cars keep their slot; the new '
                                                f'car is not admitted unchecked: {rows}')
    assert {r['mode'] for r in rows.values()} == {'mqtt_direct'}, 'no switch unverified'
    assert world.retired == [], out
    assert 'VEH-N: eligibility check failed' in out, out
    assert code == 1, f'an unverifiable new car fails the run, got {code}: {out}'


def test_dry_run_with_campaigns_table_unreadable_fails(world, minted_live, capsys):
    world.campaigns.delete()
    capsys.readouterr()
    assert _dry_run(D1) == 1
    out = capsys.readouterr().out
    assert 'eligibility check failed' in out, out
    assert 'mode=' not in out, f'no car is previewed as chosen: {out}'


def test_resumed_fwe_row_with_a_preexisting_cert_never_becomes_roster_minted(world, monkeypatch):
    """F1 with FWE drives on: a crash before the interval opens leaves a 'provisioning'
    row; the resume writes it live as fwe and never marks the certificate the roster's."""
    _flag(monkeypatch, True)
    world.add_vehicle('VEH-P', cert=True)
    world.crash['put_interval.before'] = 1
    assert world.run(D0) == 1
    assert world.roster()['VEH-P']['state'] == 'provisioning'
    assert world.run(D0) == 0
    row = world.roster()['VEH-P']
    assert (row['state'], row['mode'], row['mintedByRoster']) == ('live', 'fwe', False), row
    assert world.minted == [] and world.tagged == []


def test_resumed_row_the_roster_minted_keeps_its_record_as_fwe(world, monkeypatch):
    """A 'provisioning' row a pre-5.3 run left after minting (mintedByRoster True and the
    id recorded, crash before the interval) resumes under FWE drives as fwe and keeps
    mintedByRoster True, so a later removal still retires the roster's certificate."""
    _flag(monkeypatch, False)
    world.add_vehicle('VEH-M')
    world.crash['put_interval.before'] = 1
    assert world.run(D0) == 1
    before = world.roster()['VEH-M']
    assert (before['state'], before['mintedByRoster']) == ('provisioning', True), before
    _flag(monkeypatch, True)
    assert world.run(D0) == 0
    row = world.roster()['VEH-M']
    assert (row['state'], row['mode'], row['mintedByRoster']) == ('live', 'fwe', True), row
    assert row['mintedCertificateId'] == before['mintedCertificateId'], row
    assert world.minted == ['VEH-M'], 'no second certificate'


# ── W-N6: A5 (no snapshot odometer) ──────────────────────────────────────────

def test_existing_car_null_snapshot_odometer_is_kept_not_removed(world, minted_live, capsys):
    """C-N3(a) + W-N6: an existing live car whose snapshot odometer is null is KEPT
    (A5 soft refusal), not removed. Catches A5-no-refusal mutant (if False:)."""
    from decimal import Decimal
    world.snapshots.put_item(Item={
        'vehicleId': 'VEH-A',
        'odometer': {'value': None, 'asOf': None, 'basis': 'telematics'},
    })
    capsys.readouterr()
    code = world.run(D1)
    out = capsys.readouterr().out
    rows = world.roster()
    assert 'VEH-A' in rows, f'VEH-A must be kept when A5 fires: {out}'
    assert rows['VEH-A']['mode'] == 'mqtt_direct', f'not switched when A5 fails: {out}'
    assert 'no snapshot odometer' in out, f'must report the A5 reason: {out}'
    assert world.retired == [], f'cert must not be retired: {out}'
    assert code == 1, f'exit 1 when a car is kept but not verified: {out}'


def test_snapshot_read_error_keeps_existing_car(world, minted_live, capsys):
    """W-N6: A5 snapshot read error must RAISE (A4 path), not return a reason string.
    Catches A5-readerr-noitem (treating read error as no item → soft A5 refusal, exit 1).
    Correct: table raises → A4 fail-safe → cars kept → exit 1, message 'snapshot table
    unreadable'. Mutant: swallows exception → 'no snapshot odometer' → C-N3(a) → exit 1.
    Exit code changed from 0 to 1 by S-R3-d fix: A4 read failures now exit 1, consistent
    with the do-not-drive-recall read failure at :1153-1155."""
    world.snapshots.delete()
    capsys.readouterr()
    code = world.run(D1)
    out = capsys.readouterr().out
    rows = world.roster()
    assert sorted(rows) == ['VEH-A', 'VEH-B'], f'both cars kept on A4 error: {out}'
    assert 'snapshot table unreadable' in out, (
        f'must report the table error, not silently refuse: {out}')
    assert 'no snapshot odometer' not in out, (
        f'must not swallow the exception as a soft A5 refusal: {out}')
    assert code == 1, f'A4 fail-safe: exit 1 when table unreadable (S-R3-d): {out}'


# ── C-N3(a): keep A3-refused existing cars ───────────────────────────────────

def test_existing_car_no_running_campaign_is_kept_not_removed(world, minted_live, capsys):
    """C-N3(a): an existing live car with no RUNNING campaign is KEPT, not removed."""
    world.campaigns.delete_item(Key={'campaignId': 'live-fleet'})
    capsys.readouterr()
    code = world.run(D1)
    out = capsys.readouterr().out
    rows = world.roster()
    assert sorted(rows) == ['VEH-A', 'VEH-B'], f'cars kept when A3(campaign) fails: {out}'
    assert all(r['mode'] == 'mqtt_direct' for r in rows.values()), (
        f'no switch when campaign check fails: {out}')
    assert world.retired == [], out
    assert code == 1, f'exit 1 when cars are kept but not verified: {out}'


# ── C-N3(b): pause/resume keeps certificates under FWE ───────────────────────

def test_pause_resume_with_fwe_on_keeps_certificates(world, minted_live, capsys):
    """C-N3(b): pause (removal) with FWE drives on keeps all roster-minted certs."""
    capsys.readouterr()
    code_p = world.run(D1, '--pause')
    out_p = capsys.readouterr().out
    assert code_p == 0, out_p
    assert world.retired == [], f'certs must be kept on pause with FWE on: {out_p}'
    assert world.has_cert('VEH-A') and world.has_cert('VEH-B'), (
        f'both certs kept: {out_p}')
    assert 'FWE drives on; certificate kept' in out_p, (
        f'must print the kept-cert message: {out_p}')
    # Resume: both cars come back as fwe with their pre-existing certs.
    code_r = world.run(D2, '--resume')
    out_r = capsys.readouterr().out
    assert code_r == 0, out_r
    rows = world.roster()
    assert sorted(rows) == ['VEH-A', 'VEH-B'], f'both cars back: {out_r}'
    for vid in ('VEH-A', 'VEH-B'):
        assert rows[vid]['mode'] == 'fwe', rows[vid]
        assert rows[vid]['state'] == 'live', rows[vid]
        assert world.has_cert(vid), f'{vid} cert must survive pause+resume'
    assert world.retired == []


# ── C-N3(c): --switch-only ────────────────────────────────────────────────────

def test_switch_only_switches_specified_car_only(world, minted_live, capsys):
    """C-N3(c): --switch-only VEH-A switches only VEH-A; VEH-B stays mqtt_direct."""
    capsys.readouterr()
    code = world.run(D1, '--switch-only', 'VEH-A')
    out = capsys.readouterr().out
    rows = world.roster()
    assert rows['VEH-A']['mode'] == 'fwe', f'VEH-A should switch: {out}'
    assert rows['VEH-B']['mode'] == 'mqtt_direct', f'VEH-B should stay: {out}'
    assert code == 0, out


# ── W-R3-3: existing eligible live cars hold their slots ──────────────────────

def test_existing_live_cars_hold_slots_before_fwe_provisioned_new_car(world, minted_live, capsys):
    """W-R3-3: a pre-provisioned car (fweProvisioned=True) ranks first because its
    rank_key fwe_not=False < fwe_not=True for roster-minted cars.  Even so, both
    existing live cars must keep their slots and intervals; the new car gets no slot.
    Before the fix, the pre-provisioned car would displace the lowest-ranked live car.
    """
    world.add_vehicle('VEH-C', cert=True)   # pre-existing cert → fweProvisioned=True → rank 1
    # Sanity: VEH-C does rank first (fweProvisioned=True → fwe_not=False < True).
    from live_tier_roster import rank_vehicles, discover
    found = {v['vehicleId']: v for vl in discover(
        _h.boto3.Session(region_name='us-west-2'), _h.STAGE).values() for v in vl}
    order = [v['vehicleId'] for v in rank_vehicles(list(found.values()), n=len(found))]
    assert order[0] == 'VEH-C', f'VEH-C must rank first (fweProvisioned); got {order}'

    capsys.readouterr()
    code = world.run(D1)
    out = capsys.readouterr().out

    rows = world.roster()
    # Both existing live cars keep their slots.
    assert 'VEH-A' in rows, f'VEH-A must keep its slot: {out}'
    assert 'VEH-B' in rows, f'VEH-B must keep its slot: {out}'
    # Pre-provisioned car gets no slot (both existing cars fill the fleet).
    assert 'VEH-C' not in rows, f'VEH-C must not displace an existing car: {out}'
    # Live intervals of existing cars stay open.
    for vid in ('VEH-A', 'VEH-B'):
        ivs = world.intervals(vid)
        assert any('untilDate' not in i for i in ivs), \
            f'{vid} interval must stay open: {ivs}'
    assert code == 0, f'exit 0: both existing cars switched cleanly: {out}'


# ── W-R3-2: dry run matches --apply decisions ─────────────────────────────────

def test_dry_run_matches_apply_for_a5_kept_existing_car(world, minted_live, capsys):
    """W-R3-2 (C-N3(a)): dry run shows A5-kept car with its current mode and [!] kept,
    and exits 1 — the same exit code and per-car mode as --apply then produces."""
    from decimal import Decimal
    world.snapshots.put_item(Item={
        'vehicleId': 'VEH-A',
        'odometer': {'value': None, 'asOf': None, 'basis': 'telematics'},
    })
    capsys.readouterr()
    dry_code = _dry_run(D1)
    dry_out = capsys.readouterr().out
    apply_code = world.run(D1)
    apply_out = capsys.readouterr().out
    apply_rows = world.roster()

    # Dry run must show VEH-A as kept (A5) with its current mode.
    assert 'VEH-A' in dry_out and '; kept' in dry_out, \
        f'dry run must report VEH-A; kept for A5: {dry_out}'
    assert '  VEH-A mode=mqtt_direct' in dry_out, \
        f'dry run must show VEH-A mode=mqtt_direct (A5 keeps it): {dry_out}'
    # Dry run must show VEH-B as fwe (eligible, switches).
    assert '  VEH-B mode=fwe' in dry_out, \
        f'dry run must show VEH-B mode=fwe: {dry_out}'
    # Exit codes match.
    assert dry_code == apply_code == 1, \
        f'dry {dry_code} vs apply {apply_code}: both must exit 1 on A5-kept car'
    # --apply confirms VEH-A kept at mqtt_direct, VEH-B switched to fwe.
    assert apply_rows.get('VEH-A', {}).get('mode') == 'mqtt_direct', apply_rows
    assert apply_rows.get('VEH-B', {}).get('mode') == 'fwe', apply_rows


def test_dry_run_matches_apply_for_switch_only(world, minted_live, capsys):
    """W-R3-2 (C-N3(c)): dry run with --switch-only honours the restriction and shows
    the same mode for each car as --apply produces, with the same exit code."""
    import live_tier_roster as _m

    def _dry_with_switch(vid):
        try:
            _m.run(['--date', D1, '--switch-only', vid])
        except SystemExit as exc:
            return exc.code
        return 0

    capsys.readouterr()
    dry_code = _dry_with_switch('VEH-A')
    dry_out = capsys.readouterr().out
    apply_code = world.run(D1, '--switch-only', 'VEH-A')
    apply_out = capsys.readouterr().out
    apply_rows = world.roster()

    # Dry run previews VEH-A as fwe (switch allowed), VEH-B as mqtt_direct (not in list).
    assert '  VEH-A mode=fwe' in dry_out, \
        f'dry run must show VEH-A mode=fwe (in switch-only list): {dry_out}'
    assert '  VEH-B mode=mqtt_direct' in dry_out, \
        f'dry run must show VEH-B mode=mqtt_direct (not in switch-only list): {dry_out}'
    assert dry_code == apply_code == 0, \
        f'dry {dry_code} vs apply {apply_code}: both must exit 0'
    assert apply_rows.get('VEH-A', {}).get('mode') == 'fwe', apply_rows
    assert apply_rows.get('VEH-B', {}).get('mode') == 'mqtt_direct', apply_rows


# ── S-R3-c: unmatched --switch-only ids exit 1 ───────────────────────────────

def test_switch_only_unmatched_id_exits_1(world, minted_live, capsys):
    """S-R3-c: a --switch-only id that is not an existing mqtt_direct live car is
    reported and the run exits 1; matched ids still switch normally."""
    capsys.readouterr()
    code = world.run(D1, '--switch-only', 'VEH-A', '--switch-only', 'VEH-Z')
    out = capsys.readouterr().out
    rows = world.roster()
    # VEH-A (existing mqtt_direct) switches normally.
    assert rows.get('VEH-A', {}).get('mode') == 'fwe', \
        f'VEH-A must switch when it is in --switch-only: {out}'
    # The unmatched id is reported.
    assert 'VEH-Z' in out and 'not an existing mqtt_direct' in out, \
        f'must report VEH-Z as unmatched: {out}'
    assert code == 1, f'exit 1 when a --switch-only id is unmatched: {out}'


def test_dry_run_switch_only_unmatched_id_exits_1(world, minted_live, capsys):
    """S-R3-c: the dry run also reports an unmatched --switch-only id and exits 1."""
    import live_tier_roster as _m

    def _dry_so(vid):
        try:
            _m.run(['--date', D1, '--switch-only', vid])
        except SystemExit as exc:
            return exc.code
        return 0

    capsys.readouterr()
    code = _dry_so('VEH-Z')
    out = capsys.readouterr().out
    assert 'VEH-Z' in out and 'not an existing mqtt_direct' in out, \
        f'dry run must report VEH-Z as unmatched: {out}'
    assert code == 1, f'dry run must exit 1 on unmatched --switch-only id: {out}'


def test_dry_run_matches_apply_for_a3_kept_existing_car(world, minted_live, capsys):
    """W-R3-2 (C-N3(a)): dry run shows each existing car with its current mode and
    [!] kept when A3 (no RUNNING campaign) refuses the switch, and exits 1 —
    the same exit code and per-car mode as --apply then produces."""
    world.campaigns.delete_item(Key={'campaignId': 'live-fleet'})
    capsys.readouterr()
    dry_code = _dry_run(D1)
    dry_out = capsys.readouterr().out
    apply_code = world.run(D1)
    apply_out = capsys.readouterr().out
    apply_rows = world.roster()

    # Dry run must report both cars as kept (A3) with their current mode.
    for vid in ('VEH-A', 'VEH-B'):
        assert f'{vid}' in dry_out and '; kept' in dry_out, \
            f'dry run must report {vid}; kept for A3: {dry_out}'
        assert f'  {vid} mode=mqtt_direct' in dry_out, \
            f'dry run must show {vid} mode=mqtt_direct (A3 keeps it): {dry_out}'
    # Exit codes match.
    assert dry_code == apply_code == 1, \
        f'dry {dry_code} vs apply {apply_code}: both must exit 1 on A3-kept cars'
    # --apply confirms both cars kept at mqtt_direct.
    for vid in ('VEH-A', 'VEH-B'):
        assert apply_rows.get(vid, {}).get('mode') == 'mqtt_direct', apply_rows


def test_live_car_whose_certificate_row_is_gone_is_kept_not_removed(world, minted_live, capsys):
    """R3-x8 (cycle 3), C-N3(a): an existing live car refused by A3 for having no
    certificate row is kept on its mode with its interval open, nothing is retired,
    and the run exits 1 (an A1/A2 refusal would remove it)."""
    world.certs.delete_item(Key={'vehicleId': 'VEH-A'})
    capsys.readouterr()
    code = world.run(D1)
    out = capsys.readouterr().out
    rows = world.roster()
    assert 'VEH-A' in rows, f'kept, not removed: {out}'
    assert rows['VEH-A']['mode'] == 'mqtt_direct', rows['VEH-A']
    ivs = world.intervals('VEH-A')
    assert [(i['coverageKey'], 'untilDate' in i) for i in ivs] == [(f'live#{D0}', False)], ivs
    assert world.retired == [], out
    assert code == 1, f'a kept-but-refused car fails the run, got {code}: {out}'


def test_dry_run_allowlist_is_exactly_the_reads_it_makes():
    """S1-x6 (security cycle 1): the dry-run guard admits exactly these operations, set
    equality, so adding any operation (a write, or DescribeTable that the removed probe
    used) fails here."""
    assert _mod._DRY_RUN_OPS == frozenset({
        ('dynamodb', 'Query'), ('dynamodb', 'GetItem'), ('dynamodb', 'BatchGetItem'),
        ('athena', 'GetQueryExecution'), ('athena', 'GetQueryResults'),
        ('sts', 'GetCallerIdentity'), ('sts', 'AssumeRole'), ('sts', 'AssumeRoleWithWebIdentity'),
    }), sorted(_mod._DRY_RUN_OPS)
