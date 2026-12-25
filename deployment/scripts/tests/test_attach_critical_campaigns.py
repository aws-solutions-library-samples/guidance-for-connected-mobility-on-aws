"""attach_critical_campaigns.py (``make critical-campaigns``): refusals, idempotent re-runs, rollback.

Spec ``.kiro/specs/2026-12-10-critical-events-stage-2`` decisions 46 and 50; prompt 439. Fake tables only (keyword-
only methods like boto3's ``Table``); no AWS, no moto. Each refusal has a mutant in ``mutate_p439.py`` (spec run/).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from decimal import Decimal

import pytest
from botocore.exceptions import ClientError

_SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DEPLOYMENT = os.path.dirname(_SCRIPTS)
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
import attach_critical_campaigns as acc  # noqa: E402

REF_AZ, REF_MI = 'meridian-azimuth-v1', 'meridian-mistral-v1'
VIN_AZ, VIN_MI, VIN_X, VIN_CLOUD = 'MRDNAZ00000000001', 'MRDN0000009000001', 'MRDNXX00000000001', 'MRDNCL00000000001'
ACCOUNT = '123456789012'  # AWS docs placeholder
OTHER_ACCOUNT = '9' * 12
_REAL_GUARD = acc._install_guard  # the autouse fixture below replaces it


def _ccf(op='PutItem'):
    return ClientError({'Error': {'Code': 'ConditionalCheckFailedException', 'Message': 'x'}}, op)


def _cond_ok(expr, row, values):
    """Evaluate the condition the script sent (AND of attribute_(not_)exists(x) and x = :v), not a constant."""
    for clause in expr.split(' AND '):
        clause = clause.strip()
        m = re.fullmatch(r'attribute_(not_)?exists\((\w+)\)', clause)
        if m:
            present = row is not None and m.group(2) in row
            if present == bool(m.group(1)):
                return False
            continue
        m = re.fullmatch(r'(\w+) = (:\w+)', clause)
        assert m, f'condition clause the fake cannot evaluate: {clause!r}'
        if row is None or row.get(m.group(1)) != values[m.group(2)]:
            return False
    return True


class FakeCampaigns:
    """Conditional put/update/delete as the script calls them; records every call."""

    def __init__(self, rows=None):
        self.rows = {r['campaignId']: dict(r) for r in (rows or [])}
        self.calls = []
        self.before_write = None  # hook: called with the key before a write takes effect

    def get_item(self, *, Key, ConsistentRead=False):
        self.calls.append(('get', Key['campaignId'], ConsistentRead))
        row = self.rows.get(Key['campaignId'])
        return {'Item': dict(row)} if row else {}

    def put_item(self, *, Item, ConditionExpression=None):
        self.calls.append(('put', Item['campaignId'], ConditionExpression))
        if self.before_write:
            self.before_write(Item['campaignId'])
        if not _cond_ok(ConditionExpression, self.rows.get(Item['campaignId']), {}):
            raise _ccf()
        self.rows[Item['campaignId']] = dict(Item)

    def update_item(self, *, Key, UpdateExpression, ConditionExpression, ExpressionAttributeNames,
                    ExpressionAttributeValues):
        cid = Key['campaignId']
        self.calls.append(('update', cid, ConditionExpression))
        if self.before_write:
            self.before_write(cid)
        row = self.rows.get(cid)
        v = ExpressionAttributeValues
        if row is None or not _cond_ok(ConditionExpression, row, v):
            raise _ccf('UpdateItem')
        set_part, _, remove_part = UpdateExpression.partition(' REMOVE ')
        assert set_part.startswith('SET ') or set_part.startswith('REMOVE ') or not set_part
        if set_part.startswith('REMOVE '):
            remove_part, set_part = set_part[len('REMOVE '):], ''
        for a in [s for s in set_part[len('SET '):].split(', ') if s]:
            name, val = a.split(' = ')
            row[ExpressionAttributeNames[name]] = v[val]
        for name in [s for s in remove_part.split(', ') if s]:
            row.pop(ExpressionAttributeNames[name], None)

    def delete_item(self, *, Key, ConditionExpression=None, ExpressionAttributeValues=None):
        cid = Key['campaignId']
        self.calls.append(('delete', cid, ConditionExpression))
        row = self.rows.get(cid)
        if row is None or not _cond_ok(ConditionExpression, row, ExpressionAttributeValues or {}):
            raise _ccf('DeleteItem')
        del self.rows[cid]

    def scan(self, **kw):
        self.calls.append(('scan', kw.get('FilterExpression')))
        prefix = kw['ExpressionAttributeValues'][':p']
        items = [dict(r) for k, r in sorted(self.rows.items()) if k.startswith(prefix)]
        # Two pages, so a reader that ignores LastEvaluatedKey misses the second.
        if 'ExclusiveStartKey' not in kw and len(items) > 1:
            return {'Items': items[:1], 'LastEvaluatedKey': {'campaignId': items[0]['campaignId']}}
        return {'Items': items[1:] if 'ExclusiveStartKey' in kw else items}

    def query(self, *, IndexName, KeyConditionExpression, ExpressionAttributeNames, ExpressionAttributeValues,
              ExclusiveStartKey=None):
        self.calls.append(('query', IndexName))
        assert IndexName == 'status-index' and ExpressionAttributeValues == {':s': 'RUNNING'}
        items = [dict(r) for _, r in sorted(self.rows.items()) if r.get('status') == 'RUNNING']
        if ExclusiveStartKey is None and len(items) > 1:
            return {'Items': items[:1], 'LastEvaluatedKey': {'campaignId': items[0]['campaignId']}}
        return {'Items': items[1:] if ExclusiveStartKey is not None else items}

    def writes(self):
        return [c for c in self.calls if c[0] in ('put', 'update', 'delete')]


class FakeVehicles:
    def __init__(self, rows):
        self.rows = rows

    def get_item(self, *, Key):
        row = self.rows.get(Key['vehicleId'])
        return {'Item': dict(row)} if row else {}

    def scan(self, *, ProjectionExpression, ExclusiveStartKey=None):
        items = [dict(r) for _, r in sorted(self.rows.items())]
        half = len(items) // 2
        if ExclusiveStartKey is None:
            return {'Items': items[:half], 'LastEvaluatedKey': {'vehicleId': 'x'}}
        return {'Items': items[half:]}


class FakeModels:
    def __init__(self, rows):
        self.rows = rows
        self.scans = 0

    def scan(self, *, FilterExpression, ExpressionAttributeValues, ConsistentRead=False, ExclusiveStartKey=None):
        self.scans += 1
        sk = ExpressionAttributeValues[':sk']
        return {'Items': [r for r in self.rows if r['sk'] == sk]}


def _template(event, ref, expr='$variable.`1401` > 1.0'):
    name = f'cms-critical-{event}'
    return {'campaignId': f'{name}#{ref}', 'campaignName': name, 'status': 'ACTIVE', 'targetArn': 'template',
            'description': f'Car trigger for critical_event.{event}', 'owner': 'oem',
            'collectionScheme': {'conditionBasedCollectionScheme': {'expression': expr, 'minimumIntervalMs': 1000}},
            'signalsToCollect': [1401], 'restrictToDecoderManifest': ref}


def _templates():
    return [_template('crash_stopped', REF_AZ), _template('tire_blowout', REF_AZ),
            _template('engine_stalled_moving', REF_MI)]


def _write_dir(tmp_path, rows=None, metadata=None, name='compiled'):
    d = tmp_path / name
    d.mkdir(exist_ok=True)
    doc = {'metadata': {'java_validated': True} if metadata is None else metadata,
           'campaigns': _templates() if rows is None else rows}
    (d / 'campaigns.json').write_text(json.dumps(doc))
    return str(d)


def _vehicles():
    return FakeVehicles({
        VIN_AZ: {'vehicleId': VIN_AZ, 'vin': VIN_AZ, 'modelManifestName': 'AZIMUTH', 'dataSource': 'vehicle-telemetry'},
        VIN_MI: {'vehicleId': VIN_MI, 'vin': VIN_MI, 'modelManifestName': 'MISTRAL', 'dataSource': 'onboard-fwe'},
        VIN_X: {'vehicleId': VIN_X, 'vin': VIN_X, 'modelManifestName': 'UNCOMPILED', 'dataSource': 'vehicle-telemetry'},
        VIN_CLOUD: {'vehicleId': VIN_CLOUD, 'vin': VIN_CLOUD, 'modelManifestName': 'AZIMUTH',
                    'dataSource': 'cloud-telemetry'},
    })


def _tables(campaigns=None):
    models = FakeModels([
        {'sk': 'MODEL#AZIMUTH', 'modelManifestVersion': '2', 'status': 'ACTIVE', 'decoderManifestRef': REF_AZ},
        {'sk': 'MODEL#AZIMUTH', 'modelManifestVersion': '1', 'status': 'ACTIVE', 'decoderManifestRef': 'old'},
        {'sk': 'MODEL#MISTRAL', 'modelManifestVersion': '1', 'status': 'ACTIVE', 'decoderManifestRef': REF_MI},
        {'sk': 'MODEL#UNCOMPILED', 'modelManifestVersion': '1', 'status': 'ACTIVE', 'decoderManifestRef': 'other'},
    ])
    return {'campaigns': campaigns if campaigns is not None else FakeCampaigns(), 'vehicles': _vehicles(),
            'models': models}


@pytest.fixture(autouse=True)
def _no_guard(monkeypatch):
    monkeypatch.setattr(acc, '_install_guard', lambda args: None)


def _main(tmp_path, argv, tables, out=None, stage='staging', account=ACCOUNT):
    return acc.main(['--stage', stage] + argv, tables=tables, account=account,
                    print_fn=(out.append if out is not None else lambda *_: None))


def _attach(tmp_path, tables, vins=(VIN_AZ, VIN_MI), apply=True, in_dir=None, out=None, record='rec.json', **kw):
    argv = ['--in-dir', in_dir or _write_dir(tmp_path)]
    for v in vins:
        argv += ['--vin', v]
    if apply:
        argv += ['--apply', '--record', str(tmp_path / record)]
    return _main(tmp_path, argv, tables, out=out, **kw)


# ── what it writes ───────────────────────────────────────────────────────────────────────────────────────────────
def test_first_run_creates_templates_and_per_car_rows(tmp_path):
    t = _tables()
    assert _attach(tmp_path, t) == 0
    rows = t['campaigns'].rows
    assert sorted(rows) == sorted([r['campaignId'] for r in _templates()] + [
        f'cms-critical-crash_stopped-{VIN_AZ}', f'cms-critical-tire_blowout-{VIN_AZ}',
        f'cms-critical-engine_stalled_moving-{VIN_MI}'])
    car = rows[f'cms-critical-tire_blowout-{VIN_AZ}']
    assert car['targetArn'] == f'vehicle:{VIN_AZ}' and car['status'] == 'RUNNING'
    assert car['restrictToDecoderManifest'] == REF_AZ and car['createdAt']
    assert {c[2] for c in t['campaigns'].writes()} == {acc.PUT_CONDITION}


def test_attach_rows_carry_no_source_fleet_id_or_legacy_manifest(tmp_path):
    t = _tables()
    _attach(tmp_path, t)
    assert not [k for k, r in t['campaigns'].rows.items() if 'sourceFleetId' in r or 'decoderManifestId' in r]


def test_campaign_name_is_exactly_cms_critical_event(tmp_path):
    t = _tables()
    _attach(tmp_path, t)
    assert {r['campaignName'] for r in t['campaigns'].rows.values()} == {
        'cms-critical-crash_stopped', 'cms-critical-tire_blowout', 'cms-critical-engine_stalled_moving'}


def test_dry_run_writes_nothing(tmp_path):
    t, out = _tables(), []
    assert _attach(tmp_path, t, apply=False, out=out) == 0
    assert t['campaigns'].writes() == []
    assert any(line.startswith('CREATE') for line in out) and 'dry run' in out[-1]
    assert not (tmp_path / 'rec.json').exists()


# ── idempotent re-runs ───────────────────────────────────────────────────────────────────────────────────────────
def test_second_run_writes_nothing(tmp_path):
    t = _tables()
    assert _attach(tmp_path, t) == 0
    before = {k: dict(v) for k, v in t['campaigns'].rows.items()}
    n = len(t['campaigns'].writes())
    out = []
    assert _attach(tmp_path, t, out=out, record='rec2.json') == 0
    assert len(t['campaigns'].writes()) == n
    assert t['campaigns'].rows == before
    assert any('0 create, 0 update, 6 unchanged' in line for line in out), out
    assert not (tmp_path / 'rec2.json').exists()


def test_unchanged_ignores_sync_fields_on_a_per_car_row(tmp_path):
    """The campaign sync processor writes syncId, carSyncId, syncStatus ... onto per-car rows; not a change."""
    t = _tables()
    _attach(tmp_path, t)
    t['campaigns'].rows[f'cms-critical-tire_blowout-{VIN_AZ}'].update(
        {'syncId': 'cms-critical-tire_blowout@abc', 'syncStatus': 'HEALTHY', 'lastCheckinAt': Decimal(1)})
    n = len(t['campaigns'].writes())
    assert _attach(tmp_path, t, record='rec2.json') == 0
    assert len(t['campaigns'].writes()) == n


def test_changed_rule_updates_managed_fields_only(tmp_path):
    t = _tables()
    _attach(tmp_path, t)
    key = f'cms-critical-tire_blowout-{VIN_AZ}'
    t['campaigns'].rows[key]['syncId'] = 'keep-me'
    created = t['campaigns'].rows[key]['createdAt']
    rows = _templates()
    rows[1] = _template('tire_blowout', REF_AZ, expr='$variable.`1401` > 2.0')
    out = []
    assert _attach(tmp_path, t, in_dir=_write_dir(tmp_path, rows=rows, name='c2'), out=out, record='r2.json') == 0
    row = t['campaigns'].rows[key]
    assert row['collectionScheme']['conditionBasedCollectionScheme']['expression'] == '$variable.`1401` > 2.0'
    assert row['syncId'] == 'keep-me' and row['createdAt'] == created and row['updatedAt']
    assert sorted(c[1] for c in t['campaigns'].writes()[6:]) == sorted([key, f'cms-critical-tire_blowout#{REF_AZ}'])
    # And a third run is a no-op again.
    n = len(t['campaigns'].writes())
    assert _attach(tmp_path, t, in_dir=_write_dir(tmp_path, rows=rows, name='c3'), record='r3.json') == 0
    assert len(t['campaigns'].writes()) == n


def test_update_is_conditioned_on_what_it_read(tmp_path):
    t = _tables()
    _attach(tmp_path, t)
    rows = _templates()
    rows[0] = _template('crash_stopped', REF_AZ, expr='$variable.`1401` > 3.0')

    def bump(cid):
        if cid == f'cms-critical-crash_stopped#{REF_AZ}':
            t['campaigns'].rows[cid]['updatedAt'] = 'someone-else'
    t['campaigns'].before_write = bump
    assert _attach(tmp_path, t, in_dir=_write_dir(tmp_path, rows=rows, name='c2'), record='r2.json') == 2
    assert t['campaigns'].rows[f'cms-critical-crash_stopped#{REF_AZ}']['collectionScheme'][
        'conditionBasedCollectionScheme']['expression'] == '$variable.`1401` > 1.0'


def test_update_is_conditioned_on_updated_at_already_stamped(tmp_path):
    """A row updated once carries updatedAt; a second update is conditioned on that value."""
    t = _tables()
    _attach(tmp_path, t)
    rows = _templates()
    rows[0] = _template('crash_stopped', REF_AZ, expr='$variable.`1401` > 3.0')
    assert _attach(tmp_path, t, in_dir=_write_dir(tmp_path, rows=rows, name='c2'), record='r2.json') == 0
    key = f'cms-critical-crash_stopped#{REF_AZ}'
    assert t['campaigns'].rows[key]['updatedAt']
    rows[0] = _template('crash_stopped', REF_AZ, expr='$variable.`1401` > 4.0')

    def bump(cid):
        if cid == key:
            t['campaigns'].rows[cid]['updatedAt'] = 'someone-else'
    t['campaigns'].before_write = bump
    assert _attach(tmp_path, t, in_dir=_write_dir(tmp_path, rows=rows, name='c3'), record='r3.json') == 2
    assert t['campaigns'].rows[key]['collectionScheme']['conditionBasedCollectionScheme']['expression'] == \
        '$variable.`1401` > 3.0'


def test_stale_rows_listed_and_left(tmp_path):
    t = _tables()
    _attach(tmp_path, t)
    out = []
    rows = [r for r in _templates() if r['campaignName'] != 'cms-critical-tire_blowout']
    assert _attach(tmp_path, t, in_dir=_write_dir(tmp_path, rows=rows, name='c2'), out=out, record='r2.json') == 0
    stale = sorted(line.split()[1] for line in out if line.startswith('STALE'))
    assert stale == sorted([f'cms-critical-tire_blowout#{REF_AZ}', f'cms-critical-tire_blowout-{VIN_AZ}'])
    assert f'cms-critical-tire_blowout-{VIN_AZ}' in t['campaigns'].rows  # left, not deleted


# ── refusals: exit 2, nothing written ────────────────────────────────────────────────────────────────────────────
def _refused(tmp_path, t, capsys, needle, **kw):
    rc = _attach(tmp_path, t, **kw)
    err = capsys.readouterr().err
    assert rc == 2, err
    assert needle in err, err
    assert t['campaigns'].writes() == []


@pytest.mark.parametrize('metadata', [{'java_validated': False}, {}, {'java_validated': 'true'},
                                      {'java_validated': 1}])
def test_refuses_not_java_validated(tmp_path, capsys, metadata):
    _refused(tmp_path, _tables(), capsys, 'java_validated', in_dir=_write_dir(tmp_path, metadata=metadata))


def test_refuses_no_metadata_and_empty_campaigns(tmp_path, capsys):
    d = tmp_path / 'old'
    d.mkdir()
    (d / 'campaigns.json').write_text(json.dumps(_templates()))
    _refused(tmp_path, _tables(), capsys, 'no metadata', in_dir=str(d))
    _refused(tmp_path, _tables(), capsys, 'empty', in_dir=_write_dir(tmp_path, rows=[], name='e'))


@pytest.mark.parametrize('mutate,needle', [
    (lambda r: r.update(campaignName='cms-critical-Tire'), 'not exactly cms-critical-'),
    (lambda r: r.update(campaignName='cms-safety-tire_blowout'), 'not exactly cms-critical-'),
    (lambda r: r.update(campaignId='cms-critical-tire_blowout'), 'does not match'),
    (lambda r: r.update(targetArn='fleet:f1'), 'not "template"'),
    (lambda r: r.update(sourceFleetId='f1'), 'carries sourceFleetId'),
    (lambda r: r.update(decoderManifestId='retired-base-v1'), 'carries decoderManifestId'),
    (lambda r: r.update(createdAt='x'), 'unknown key'),
    (lambda r: r.update(restrictToDecoderManifest='a@b', campaignId='cms-critical-tire_blowout#a@b'),
     'not a decoder manifest name'),
])
def test_refuses_bad_compiled_row(tmp_path, capsys, mutate, needle):
    rows = _templates()
    mutate(rows[1])
    _refused(tmp_path, _tables(), capsys, needle, in_dir=_write_dir(tmp_path, rows=rows))


def test_refuses_duplicate_campaign_id(tmp_path, capsys):
    rows = _templates() + [_template('crash_stopped', REF_AZ)]
    _refused(tmp_path, _tables(), capsys, 'duplicate campaignId', in_dir=_write_dir(tmp_path, rows=rows))


@pytest.mark.parametrize('vin,needle', [
    ('MRDNNONE000000001', 'no row in the vehicles table'),
    (VIN_X, 'no compiled row is pinned'),
    (VIN_CLOUD, 'not an FWE car'),
    (' ' + VIN_AZ, 'empty or padded'),
])
def test_refuses_vin_that_does_not_resolve(tmp_path, capsys, vin, needle):
    # VIN_AZ first: a good car before a bad one still writes nothing.
    _refused(tmp_path, _tables(), capsys, needle, vins=(VIN_AZ, vin))


def test_refuses_vin_whose_row_names_another_vin(tmp_path, capsys):
    t = _tables()
    t['vehicles'].rows[VIN_AZ]['vin'] = 'OTHER'
    _refused(tmp_path, t, capsys, 'names vin', vins=(VIN_AZ,))


def test_refuses_model_not_active(tmp_path, capsys):
    t = _tables()
    for r in t['models'].rows:
        if r['sk'] == 'MODEL#MISTRAL':
            r['status'] = 'DRAFT'
    _refused(tmp_path, t, capsys, VIN_MI, vins=(VIN_AZ, VIN_MI))


def test_refuses_repeated_vin(tmp_path, capsys):
    _refused(tmp_path, _tables(), capsys, 'repeated', vins=(VIN_AZ, VIN_AZ))


@pytest.mark.parametrize('stored,needle', [
    ({'sourceFleetId': 'f1'}, 'carries sourceFleetId'),
    ({'decoderManifestId': 'retired-base-v1'}, 'carries decoderManifestId'),
    ({'createdAt': None}, 'no createdAt'),
    ({'targetArn': 'fleet:f1'}, 'stored targetArn'),
    ({'campaignName': 'cms-critical-other'}, 'stored campaignName'),
])
def test_refuses_stored_row_it_must_not_touch(tmp_path, capsys, stored, needle):
    t = _tables()
    _attach(tmp_path, t)
    key = f'cms-critical-engine_stalled_moving-{VIN_MI}'  # the last planned row: refusal is before any write
    t['campaigns'].rows[key].update(stored)
    if stored.get('createdAt', 'x') is None:
        del t['campaigns'].rows[key]['createdAt']
    n = len(t['campaigns'].writes())
    rows = _templates()
    rows[0] = _template('crash_stopped', REF_AZ, expr='$variable.`1401` > 9.0')  # so the run has a write to do
    rc = _attach(tmp_path, t, in_dir=_write_dir(tmp_path, rows=rows, name='c2'), record='r2.json')
    err = capsys.readouterr().err
    assert rc == 2 and needle in err, err
    assert len(t['campaigns'].writes()) == n


def test_refuses_prod_without_confirm(tmp_path, capsys):
    _refused(tmp_path, _tables(), capsys, 'is prod', stage='prod')
    _refused(tmp_path, _tables(), capsys, 'is prod', stage='prd')


def test_refuses_confirm_prod_for_another_account(tmp_path, capsys):
    t = _tables()
    rc = _main(tmp_path, ['--in-dir', _write_dir(tmp_path), '--vin', VIN_AZ, '--apply', '--record',
                          str(tmp_path / 'r.json'), '--confirm-prod', OTHER_ACCOUNT], t, stage='prod')
    assert rc == 2 and 'not the caller account' in capsys.readouterr().err
    assert t['campaigns'].writes() == []


def test_prod_with_matching_confirm_writes(tmp_path):
    t = _tables()
    rc = _main(tmp_path, ['--in-dir', _write_dir(tmp_path), '--vin', VIN_AZ, '--apply', '--record',
                          str(tmp_path / 'r.json'), '--confirm-prod', ACCOUNT], t, stage='prod')
    assert rc == 0 and t['campaigns'].writes()


def test_refuses_no_target(tmp_path, capsys):
    _refused(tmp_path, _tables(), capsys, 'name the cars', vins=())


# ── --all-fwe-cars ───────────────────────────────────────────────────────────────────────────────────────────────
def test_all_fwe_cars_attaches_fwe_cars_and_skips_the_rest(tmp_path):
    t, out = _tables(), []
    rc = _main(tmp_path, ['--in-dir', _write_dir(tmp_path), '--all-fwe-cars', '--apply', '--record',
                          str(tmp_path / 'r.json')], t, out=out)
    assert rc == 0
    cars = {r['targetArn'] for r in t['campaigns'].rows.values() if r['targetArn'] != 'template'}
    assert cars == {f'vehicle:{VIN_AZ}', f'vehicle:{VIN_MI}'}  # both scan pages read; cloud car not scanned in
    assert any(line.startswith(f'SKIP {VIN_X}') for line in out), out
    assert t['models'].scans == 3  # one read per model, not per car


def test_all_fwe_cars_over_max_cars_refused(tmp_path, capsys):
    t = _tables()
    rc = _main(tmp_path, ['--in-dir', _write_dir(tmp_path), '--all-fwe-cars', '--max-cars', '2', '--apply',
                          '--record', str(tmp_path / 'r.json')], t)
    assert rc == 2 and 'over --max-cars 2' in capsys.readouterr().err
    assert t['campaigns'].writes() == []


# ── run record and rollback ──────────────────────────────────────────────────────────────────────────────────────
def test_record_is_written_before_each_write(tmp_path):
    t = _tables()
    rec = tmp_path / 'rec.json'
    seen = []
    t['campaigns'].before_write = lambda cid: seen.append(
        [e['campaignId'] for e in json.loads(rec.read_text())['entries']][-1])
    _attach(tmp_path, t)
    assert seen == [c[1] for c in t['campaigns'].writes()]


def test_rollback_undoes_creates_and_updates(tmp_path):
    t = _tables()
    _attach(tmp_path, t, record='r1.json')
    after_first = {k: dict(v) for k, v in t['campaigns'].rows.items()}
    rows = _templates()
    rows[1] = _template('tire_blowout', REF_AZ, expr='$variable.`1401` > 2.0')
    t['vehicles'].rows['MRDNAZ00000000002'] = {'vehicleId': 'MRDNAZ00000000002', 'vin': 'MRDNAZ00000000002',
                                               'modelManifestName': 'AZIMUTH', 'dataSource': 'vehicle-telemetry'}
    assert _attach(tmp_path, t, vins=(VIN_AZ, VIN_MI, 'MRDNAZ00000000002'),
                   in_dir=_write_dir(tmp_path, rows=rows, name='c2'), record='r2.json') == 0
    assert 'cms-critical-crash_stopped-MRDNAZ00000000002' in t['campaigns'].rows
    rc = _main(tmp_path, ['--rollback', str(tmp_path / 'r2.json'), '--apply'], t)
    assert rc == 0
    assert t['campaigns'].rows == after_first


def test_rollback_leaves_a_row_changed_since(tmp_path):
    t = _tables()
    _attach(tmp_path, t, record='r1.json')
    key = f'cms-critical-crash_stopped-{VIN_AZ}'
    t['campaigns'].rows[key]['createdAt'] = 'rewritten-by-someone'
    out = []
    assert _main(tmp_path, ['--rollback', str(tmp_path / 'r1.json'), '--apply'], t, out=out) == 1
    assert key in t['campaigns'].rows
    assert len(t['campaigns'].rows) == 0 + 1


def test_rollback_refuses_record_for_another_table(tmp_path, capsys):
    t = _tables()
    _attach(tmp_path, t, record='r1.json')
    assert _main(tmp_path, ['--rollback', str(tmp_path / 'r1.json'), '--apply'], t, stage='dev') == 2
    assert 'not' in capsys.readouterr().err


def test_partial_write_exits_1_and_names_rollback(tmp_path, capsys):
    t = _tables()
    planned_third = f'cms-critical-engine_stalled_moving#{REF_MI}'

    def race(cid):
        if cid == planned_third:
            t['campaigns'].rows[cid] = {'campaignId': cid}
    t['campaigns'].before_write = race
    assert _attach(tmp_path, t) == 1
    assert '--rollback' in capsys.readouterr().err


# ── guard and make target ────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize('argv,allowed', [([], None), (['--apply'], {'PutItem', 'UpdateItem'}),
                                          (['--rollback', 'r.json'], None),
                                          (['--rollback', 'r.json', '--apply'], {'DeleteItem', 'UpdateItem'})])
def test_guard_per_mode(monkeypatch, argv, allowed):
    import readonly_guard
    calls = []
    monkeypatch.setattr(readonly_guard, 'install_process_guard', lambda: calls.append(None))
    monkeypatch.setattr(readonly_guard, 'install_allowlist_guard', lambda s: calls.append(set(s)))
    args = acc.build_parser().parse_args(['--stage', 'staging'] + argv)
    _REAL_GUARD(args)
    assert calls == [allowed]


def test_dry_run_guard_installed_before_any_client(tmp_path, monkeypatch):
    order = []
    monkeypatch.setattr(acc, '_install_guard', lambda args: order.append('guard'))
    monkeypatch.setattr(acc, '_tables', lambda args: order.append('tables') or _tables())
    acc.main(['--stage', 'staging', '--in-dir', _write_dir(tmp_path), '--vin', VIN_AZ], print_fn=lambda *_: None)
    assert order == ['guard', 'tables']


def _make_n(env):
    return subprocess.run(['make', '-n', 'critical-campaigns', 'DEPLOYMENT_STAGE=staging', 'AWS_REGION=us-west-2'],
                          cwd=_DEPLOYMENT, env={**os.environ, **env}, capture_output=True, text=True)


def test_make_target_compiles_with_the_java_check_then_attaches():
    recipe = _make_n({}).stdout
    assert 'compile_critical_campaigns.py --out-dir' in recipe
    assert '--no-java-check' not in recipe
    assert recipe.index('compile_critical_campaigns.py') < recipe.index('attach_critical_campaigns.py $args --in-dir')
    assert 'set -ef' in recipe  # stop on a failed compile; no globbing of VINS


def _run_make_shell(env, tmp_path):
    """Run the recipe with both Python steps replaced by echo, so only the shell logic runs."""
    recipe = _make_n({}).stdout
    body = recipe.replace('.venv/bin/python scripts/compile_critical_campaigns.py', 'echo COMPILE') \
                 .replace('.venv/bin/python scripts/attach_critical_campaigns.py', 'echo ATTACH')
    return subprocess.run(['sh', '-c', body], cwd=tmp_path, env={**os.environ, 'TMPDIR': str(tmp_path), **env},
                          capture_output=True, text=True)


@pytest.mark.parametrize('env,code,needle', [
    ({}, 2, 'name the cars'),
    ({'VINS': 'MRDN1 MRDN2', 'ALL_FWE_CARS': '1'}, 2, 'not both'),
    ({'VINS': 'MRDN1;rm'}, 2, 'not a VIN'),
    ({'VINS': '*'}, 2, 'not a VIN'),
    ({'VINS': 'MRDN1', 'CONFIRM_PROD': '12x'}, 2, 'digits only'),
    ({'VINS': 'MRDN1 MRDN2'}, 0, 'ATTACH --stage staging --region us-west-2 --vin MRDN1 --vin MRDN2 --in-dir'),
    ({'VINS': 'MRDN1', 'APPLY': '1'}, 0, '--apply --vin MRDN1 --in-dir'),
    ({'ALL_FWE_CARS': '1'}, 0, '--all-fwe-cars --max-cars 500 --in-dir'),
    ({'ROLLBACK': 'r.json'}, 0, 'ATTACH --stage staging --region us-west-2 --rollback r.json'),
    ({'ROLLBACK': 'r.json', 'APPLY': '1'}, 0, 'ATTACH --stage staging --region us-west-2 --apply --rollback r.json'),
])
def test_make_target_shell(tmp_path, env, code, needle):
    clean = {k: '' for k in ('VINS', 'ALL_FWE_CARS', 'APPLY', 'CONFIRM_PROD', 'MAX_CARS', 'ROLLBACK')}
    proc = _run_make_shell({**clean, **env}, tmp_path)
    assert proc.returncode == code, proc.stdout + proc.stderr
    assert needle in proc.stdout + proc.stderr, proc.stdout + proc.stderr
    if code == 0:
        assert ('COMPILE' in proc.stdout) == ('ROLLBACK' not in env)  # a rollback doesn't compile
    assert not [p for p in os.listdir(tmp_path) if p.startswith('cms-critical-campaigns.')]  # temp dir removed


# ── review p439 cycle 1 ──────────────────────────────────────────────────────────────────────────────────────────
def test_condition_constants_are_pinned():
    """C1: the fake evaluates what it is sent; these pin what is sent."""
    assert acc.PUT_CONDITION == 'attribute_not_exists(campaignId)'
    nc = 'attribute_not_exists(sourceFleetId) AND attribute_not_exists(decoderManifestId)'
    assert acc.NO_CASCADE == nc
    assert acc.DELETE_CONDITION == 'createdAt = :c AND ' + nc
    assert acc.RESTORE_CONDITION == 'updatedAt = :u AND ' + nc
    assert acc.update_condition({'createdAt': 'c'}) == (
        'createdAt = :c AND attribute_not_exists(updatedAt) AND ' + nc, {':c': 'c'})
    assert acc.update_condition({'createdAt': 'c', 'updatedAt': 'u'}) == (
        'createdAt = :c AND updatedAt = :u0 AND ' + nc, {':c': 'c', ':u0': 'u'})


def test_create_never_overwrites_a_row_that_appears(tmp_path):
    t = _tables()
    key = f'cms-critical-crash_stopped#{REF_AZ}'
    foreign = {'campaignId': key, 'note': 'not ours'}
    t['campaigns'].before_write = lambda cid: t['campaigns'].rows.setdefault(cid, dict(foreign)) if cid == key else None
    assert _attach(tmp_path, t) == 2
    assert t['campaigns'].rows[key] == foreign


def test_rollback_leaves_an_updated_row_changed_since(tmp_path):
    t = _tables()
    _attach(tmp_path, t, record='r1.json')
    rows = _templates()
    rows[1] = _template('tire_blowout', REF_AZ, expr='$variable.`1401` > 2.0')
    assert _attach(tmp_path, t, in_dir=_write_dir(tmp_path, rows=rows, name='c2'), record='r2.json') == 0
    key = f'cms-critical-tire_blowout-{VIN_AZ}'
    t['campaigns'].rows[key]['updatedAt'] = 'a-later-run'
    t['campaigns'].rows[key]['collectionScheme'] = {'later': True}
    assert _main(tmp_path, ['--rollback', str(tmp_path / 'r2.json'), '--apply'], t) == 1
    assert t['campaigns'].rows[key]['collectionScheme'] == {'later': True}


def test_update_removes_a_managed_key_the_plan_lacks_then_settles(tmp_path):
    t = _tables()
    _attach(tmp_path, t)
    rows = _templates()
    del rows[1]['description']
    key = f'cms-critical-tire_blowout-{VIN_AZ}'
    assert _attach(tmp_path, t, in_dir=_write_dir(tmp_path, rows=rows, name='c2'), record='r2.json') == 0
    assert 'description' not in t['campaigns'].rows[key]
    assert 'description' not in t['campaigns'].rows[f'cms-critical-tire_blowout#{REF_AZ}']
    n = len(t['campaigns'].writes())
    assert _attach(tmp_path, t, in_dir=_write_dir(tmp_path, rows=rows, name='c3'), record='r3.json') == 0
    assert len(t['campaigns'].writes()) == n


def test_rollback_of_a_second_update_restores_the_first_updates_stamp(tmp_path):
    t = _tables()
    _attach(tmp_path, t, record='r1.json')
    key = f'cms-critical-tire_blowout-{VIN_AZ}'
    rows = _templates()
    rows[1] = _template('tire_blowout', REF_AZ, expr='$variable.`1401` > 2.0')
    assert _attach(tmp_path, t, in_dir=_write_dir(tmp_path, rows=rows, name='c2'), record='r2.json') == 0
    after_second = dict(t['campaigns'].rows[key])
    assert after_second['updatedAt']
    rows[1] = _template('tire_blowout', REF_AZ, expr='$variable.`1401` > 5.0')
    assert _attach(tmp_path, t, in_dir=_write_dir(tmp_path, rows=rows, name='c3'), record='r3.json') == 0
    assert _main(tmp_path, ['--rollback', str(tmp_path / 'r3.json'), '--apply'], t) == 0
    assert t['campaigns'].rows[key] == after_second


def test_non_conditional_error_after_writes_names_the_record(tmp_path, capsys):
    t = _tables()
    third = f'cms-critical-engine_stalled_moving#{REF_MI}'

    def throttle(cid):
        if cid == third:
            raise ClientError({'Error': {'Code': 'ProvisionedThroughputExceededException', 'Message': 'x'}}, 'PutItem')
    t['campaigns'].before_write = throttle
    out = []
    assert _attach(tmp_path, t, out=out) == 1
    err = capsys.readouterr().err
    record = str(tmp_path / 'rec.json')
    assert f'--rollback {record}' in err and '2 row(s) written' in err, err
    assert any(record in line for line in out)  # printed before the first write
    # The rollback it names is clean: rows 1-2 removed, the never-written row 3 is not a failure.
    t['campaigns'].before_write = None
    out = []
    assert _main(tmp_path, ['--rollback', record, '--apply'], t, out=out) == 0, out
    assert t['campaigns'].rows == {}
    assert any(f'{third}: not written by this run' in line for line in out), out
    assert '2 row(s) rolled back, 1 not written' in out[-1], out


def test_refuses_template_without_owner(tmp_path, capsys):
    rows = _templates()
    del rows[0]['owner']
    _refused(tmp_path, _tables(), capsys, 'no owner', in_dir=_write_dir(tmp_path, rows=rows))


@pytest.mark.parametrize('stage', ['production', 'prod-eu'])
def test_refuses_prod_like_stage_without_confirm(tmp_path, capsys, stage):
    _refused(tmp_path, _tables(), capsys, 'is prod', stage=stage)


def test_update_prints_the_changed_keys(tmp_path):
    t = _tables()
    _attach(tmp_path, t)
    rows = _templates()
    rows[1] = _template('tire_blowout', REF_AZ, expr='$variable.`1401` > 2.0')
    out = []
    _attach(tmp_path, t, in_dir=_write_dir(tmp_path, rows=rows, name='c2'), apply=False, out=out)
    assert f'UPDATE    cms-critical-tire_blowout-{VIN_AZ} (collectionScheme)' in out, out


# ── W5: per-car sample memory, as assign_campaign checks it ──────────────────────────────────────────────────────
def _fake_estimate(monkeypatch, limit):
    """Refuse when a car's campaign set has more than *limit* signal groups; record what each call saw."""
    import fwe_collection_estimate
    seen = []

    def estimate(campaigns, profile, *, lake_enabled):
        assert lake_enabled is True
        seen.append(campaigns)
        n = sum(len(c['signal_groups']) for c in campaigns)
        return {'refusals': [{'code': 'SAMPLE_MEMORY_OVER_FWE_LIMIT', 'reason': f'{n} groups'}] if n > limit else []}
    monkeypatch.setattr(fwe_collection_estimate, 'estimate', estimate)
    return seen


def _busy_car(t, vin, n_signals=4):
    """A RUNNING non-critical campaign (4 signals) on *vin*, and a STALE cms-critical row (50 signals) that keeps
    running there, so both count."""
    t['campaigns'].rows[f'other-{vin}'] = {
        'campaignId': f'other-{vin}', 'campaignName': 'other', 'targetArn': f'vehicle:{vin}', 'status': 'RUNNING',
        'collectionScheme': {'timeBasedCollectionScheme': {'periodMs': 1000}}, 'signalsToCollect': list(range(n_signals))}
    t['campaigns'].rows[f'cms-critical-old-{vin}'] = {
        'campaignId': f'cms-critical-old-{vin}', 'campaignName': 'cms-critical-old', 'targetArn': f'vehicle:{vin}',
        'status': 'RUNNING', 'collectionScheme': {'timeBasedCollectionScheme': {'periodMs': 1000}},
        'signalsToCollect': list(range(100, 150)), 'createdAt': 'x'}


def test_vin_over_sample_memory_refused(tmp_path, capsys, monkeypatch):
    seen = _fake_estimate(monkeypatch, limit=5)
    t = _tables()
    _busy_car(t, VIN_AZ)  # 4 other + 50 stale + 2 planned (crash_stopped, tire_blowout) = 56 > 5
    _refused(tmp_path, t, capsys, f'--vin {VIN_AZ}: over the FleetWise Edge sample memory', vins=(VIN_MI, VIN_AZ))
    assert sorted(sum(len(c['signal_groups']) for c in s) for s in seen) == [1, 56]


def test_memory_sum_counts_other_and_stale_rows(tmp_path, monkeypatch):
    seen = _fake_estimate(monkeypatch, limit=56)
    t = _tables()
    _busy_car(t, VIN_AZ)
    assert _attach(tmp_path, t, vins=(VIN_AZ,)) == 0
    assert [sum(len(c['signal_groups']) for c in s) for s in seen] == [56]


def test_memory_sum_does_not_count_a_planned_row_twice(tmp_path, monkeypatch):
    """A car's stored cms-critical rows that this plan writes again (UNCHANGED or UPDATE) count once."""
    t = _tables()
    _attach(tmp_path, t, vins=(VIN_AZ,))
    seen = _fake_estimate(monkeypatch, limit=99)
    rows = _templates()
    rows[1] = _template('tire_blowout', REF_AZ, expr='$variable.`1401` > 2.0')  # one UPDATE, one UNCHANGED
    assert _attach(tmp_path, t, vins=(VIN_AZ,), in_dir=_write_dir(tmp_path, rows=rows, name='c2'),
                   record='r2.json') == 0
    assert [sum(len(c['signal_groups']) for c in s) for s in seen] == [2]


def test_memory_sum_counts_all_target_rows(tmp_path, capsys, monkeypatch):
    _fake_estimate(monkeypatch, limit=5)
    t = _tables()
    t['campaigns'].rows['fleet-wide'] = {
        'campaignId': 'fleet-wide', 'campaignName': 'fleet-wide', 'targetArn': 'all', 'status': 'RUNNING',
        'collectionScheme': {'timeBasedCollectionScheme': {'periodMs': 1000}}, 'signalsToCollect': [1, 2, 3, 4]}
    _refused(tmp_path, t, capsys, f'--vin {VIN_AZ}: over the FleetWise Edge sample memory', vins=(VIN_AZ,))


def test_memory_sum_skips_unreadable_and_zero_interval_rows(tmp_path, monkeypatch):
    import campaign_options
    seen = _fake_estimate(monkeypatch, limit=99)
    real = campaign_options.estimator_groups

    def groups(content):
        name = (content.get('collectionScheme') or {}).get('marker')
        if name == 'unreadable':
            raise ValueError('bad scheme')
        out = real(content)
        if name == 'zero':
            out = {**out, 'upload_interval_s': 0}
        return out
    monkeypatch.setattr(campaign_options, 'estimator_groups', groups)
    t = _tables()
    for marker in ('unreadable', 'zero'):
        t['campaigns'].rows[marker] = {
            'campaignId': marker, 'campaignName': marker, 'targetArn': f'vehicle:{VIN_AZ}', 'status': 'RUNNING',
            'collectionScheme': {'timeBasedCollectionScheme': {'periodMs': 1000}, 'marker': marker},
            'signalsToCollect': [1, 2, 3]}
    assert _attach(tmp_path, t, vins=(VIN_AZ,)) == 0
    assert [sum(len(c['signal_groups']) for c in s) for s in seen] == [2]


def test_memory_check_counts_only_the_memory_refusal(tmp_path, monkeypatch):
    import fwe_collection_estimate
    monkeypatch.setattr(fwe_collection_estimate, 'estimate', lambda c, p, *, lake_enabled: {
        'refusals': [{'code': 'SINGLE_PART_OVER_IOT_PAYLOAD', 'reason': 'x'},
                     {'code': 'MULTI_SAMPLE_NEEDS_LAKE', 'reason': 'y'}]})
    t = _tables()
    assert _attach(tmp_path, t, vins=(VIN_AZ,)) == 0


def test_all_fwe_cars_skips_a_car_over_sample_memory(tmp_path, monkeypatch):
    _fake_estimate(monkeypatch, limit=5)
    t, out = _tables(), []
    _busy_car(t, VIN_AZ)
    rc = _main(tmp_path, ['--in-dir', _write_dir(tmp_path), '--all-fwe-cars', '--apply', '--record',
                          str(tmp_path / 'r.json')], t, out=out)
    assert rc == 0
    assert any(line.startswith(f'SKIP {VIN_AZ}: over the FleetWise Edge sample memory') for line in out), out
    cars = {r['targetArn'] for r in t['campaigns'].rows.values()
            if r['campaignName'].startswith('cms-critical-') and r['targetArn'] != 'template'
            and r['campaignId'] != f'cms-critical-old-{VIN_AZ}'}
    assert cars == {f'vehicle:{VIN_MI}'}


def test_real_estimator_accepts_the_shipped_compile_on_an_idle_car(tmp_path):
    """The real estimator over the checked-in compile's rows for one model: no memory refusal."""
    t = _tables()
    assert acc.car_memory_errors(t['campaigns'], acc.plan_items(_templates(), [(VIN_AZ, REF_AZ)]),
                                 [(VIN_AZ, REF_AZ)]) == {}


# ── make target shell guards (review suggestions) ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize('env,code,needle', [
    ({'ALL_FWE_CARS': '0'}, 2, 'name the cars'),            # 0 is off, not "all cars"
    ({'ALL_FWE_CARS': '0', 'VINS': 'MRDN1'}, 0, '--vin MRDN1 --in-dir'),
    ({'ALL_FWE_CARS': 'yes'}, 2, 'ALL_FWE_CARS is 1 or unset'),
    ({'VINS': 'MRDN1', 'APPLY': 'yes'}, 2, 'APPLY is 1 or unset'),
    ({'ALL_FWE_CARS': '1', 'MAX_CARS': '5 --apply'}, 2, 'digits only'),
])
def test_make_target_shell_flags(tmp_path, env, code, needle):
    test_make_target_shell(tmp_path, env, code, needle)


def test_make_target_does_not_glob_vins(tmp_path):
    (tmp_path / 'ABC123').write_text('')
    clean = {k: '' for k in ('VINS', 'ALL_FWE_CARS', 'APPLY', 'CONFIRM_PROD', 'MAX_CARS', 'ROLLBACK')}
    proc = _run_make_shell({**clean, 'VINS': 'A*'}, tmp_path)
    assert proc.returncode == 2 and 'not a VIN' in proc.stdout + proc.stderr, proc.stdout + proc.stderr


# ── security review p439 cycle 1 ─────────────────────────────────────────────────────────────────────────────────
def _forge(tmp_path, record):
    path = tmp_path / 'forged.json'
    path.write_text(json.dumps(record))
    return str(path)


def _first_run(tmp_path):
    t = _tables()
    _attach(tmp_path, t, record='r1.json')
    return t, json.loads((tmp_path / 'r1.json').read_text())


def test_rollback_refuses_a_non_critical_id(tmp_path, capsys):
    """Probe (a): a forged CREATE entry naming another template must not delete it."""
    t, rec = _first_run(tmp_path)
    t['campaigns'].rows['cms-fleet-telemetry-60s'] = {'campaignId': 'cms-fleet-telemetry-60s', 'createdAt': rec['stamp'],
                                                      'targetArn': 'template'}
    n = len(t['campaigns'].writes())
    rec['entries'] = [{'campaignId': 'cms-fleet-telemetry-60s', 'action': 'CREATE', 'status': 'written'}]
    assert _main(tmp_path, ['--rollback', _forge(tmp_path, rec), '--apply'], t) == 2
    assert 'not a cms-critical-* row' in capsys.readouterr().err
    assert 'cms-fleet-telemetry-60s' in t['campaigns'].rows and len(t['campaigns'].writes()) == n


@pytest.mark.parametrize('before,needle', [
    ({'targetArn': 'all'}, 'not'),                                    # probe (b): fleet-wide restore
    ({'campaignName': 'cms-critical-other'}, 'not'),
    ({'sourceFleetId': 'f1'}, 'outside the managed ones'),
])
def test_rollback_refuses_a_forged_before_image(tmp_path, capsys, before, needle):
    t, rec = _first_run(tmp_path)
    key = f'cms-critical-tire_blowout-{VIN_AZ}'
    base = acc._managed(t['campaigns'].rows[key])
    rec['entries'] = [{'campaignId': key, 'action': 'UPDATE', 'status': 'written', 'before': {**json.loads(
        json.dumps(base, default=acc._json_default)), **before}, 'before_updatedAt': None}]
    t['campaigns'].rows[key]['updatedAt'] = rec['stamp']
    n = len(t['campaigns'].writes())
    assert _main(tmp_path, ['--rollback', _forge(tmp_path, rec), '--apply'], t) == 2
    assert needle in capsys.readouterr().err
    assert t['campaigns'].rows[key]['targetArn'] == f'vehicle:{VIN_AZ}' and len(t['campaigns'].writes()) == n


@pytest.mark.parametrize('owner', [None, '', 'fleet:evil', 'OEM', ' oem'])
def test_rollback_refuses_a_before_image_whose_owner_is_not_oem(tmp_path, capsys, owner):
    """p424s3 c1 S1: a restore would SET (or REMOVE) owner from the record, handing the row to another owner."""
    t, rec = _first_run(tmp_path)
    key = f'cms-critical-tire_blowout-{VIN_AZ}'
    before = json.loads(json.dumps(acc._managed(t['campaigns'].rows[key]), default=acc._json_default))
    if owner is None:
        del before['owner']
    else:
        before['owner'] = owner
    rec['entries'] = [{'campaignId': key, 'action': 'UPDATE', 'status': 'written', 'before': before,
                       'before_updatedAt': None}]
    t['campaigns'].rows[key]['updatedAt'] = rec['stamp']
    n = len(t['campaigns'].writes())
    assert _main(tmp_path, ['--rollback', _forge(tmp_path, rec), '--apply'], t) == 2
    assert 'before owner' in capsys.readouterr().err
    assert t['campaigns'].rows[key]['owner'] == 'oem' and len(t['campaigns'].writes()) == n


def test_rollback_accepts_a_before_image_owned_by_oem(tmp_path):
    """The positive side of the owner check: an honest record still restores."""
    t, rec = _first_run(tmp_path)
    key = f'cms-critical-tire_blowout-{VIN_AZ}'
    before = json.loads(json.dumps(acc._managed(t['campaigns'].rows[key]), default=acc._json_default))
    rec['entries'] = [{'campaignId': key, 'action': 'UPDATE', 'status': 'written', 'before': before,
                       'before_updatedAt': None}]
    t['campaigns'].rows[key]['updatedAt'] = rec['stamp']
    assert _main(tmp_path, ['--rollback', _forge(tmp_path, rec), '--apply'], t) == 0
    assert t['campaigns'].rows[key]['owner'] == 'oem' and 'updatedAt' not in t['campaigns'].rows[key]


def test_oem_owner_is_the_compilers_owner():
    import compile_critical_campaigns as ccc
    assert acc.OEM_OWNER == ccc._OWNER == 'oem'


@pytest.mark.parametrize('action', ['CREATE', 'UPDATE'])
@pytest.mark.parametrize('owner', [None, '', 7])
def test_write_all_refuses_a_row_without_owner_before_any_write(tmp_path, action, owner):
    """p424s3 c1 S2: the writer fails closed whatever its caller passes; the good row first is not written either."""
    good = acc.attach_item(_template('crash_stopped', REF_AZ), VIN_AZ)
    bad = acc.attach_item(_template('tire_blowout', REF_AZ), VIN_AZ)
    if owner is None:
        del bad['owner']
    else:
        bad['owner'] = owner
    stored = {**bad, 'owner': 'oem', 'createdAt': '2026-12-18T10:00:00+00:00'} if action == 'UPDATE' else None
    tbl = FakeCampaigns([stored] if stored else [])
    record = {'table': 'cms-staging-campaigns', 'stamp': '2026-12-19T10:00:00+00:00', 'entries': []}
    path = tmp_path / 'r.json'
    with pytest.raises(acc.Refusal, match='no owner'):
        acc._write_all(tbl, [('CREATE', good, None), (action, bad, stored)], record, str(path), record['stamp'],
                       lambda *_: None)
    assert tbl.writes() == [] and record['entries'] == [] and not path.exists()


@pytest.mark.parametrize('stamp', ['yesterday', '2026-12-18T10:00:00', '2026-12-18T10:00:00+01:00', None])
def test_rollback_refuses_a_bad_stamp(tmp_path, capsys, stamp):
    t, rec = _first_run(tmp_path)
    rec['stamp'] = stamp
    assert _main(tmp_path, ['--rollback', _forge(tmp_path, rec), '--apply'], t) == 2
    assert 'not an ISO-8601 UTC time' in capsys.readouterr().err


def test_rollback_refuses_an_unknown_action(tmp_path, capsys):
    t, rec = _first_run(tmp_path)
    rec['entries'][0]['action'] = 'DELETE'
    assert _main(tmp_path, ['--rollback', _forge(tmp_path, rec), '--apply'], t) == 2
    assert 'action' in capsys.readouterr().err


def test_rollback_record_checked_before_any_client(tmp_path, monkeypatch):
    t, rec = _first_run(tmp_path)
    rec['entries'] = [{'campaignId': 'x', 'action': 'CREATE', 'status': 'written'}]
    order = []
    monkeypatch.setattr(acc, '_install_guard', lambda args: order.append('guard'))
    monkeypatch.setattr(acc, '_tables', lambda args: order.append('tables') or t)
    assert acc.main(['--stage', 'staging', '--rollback', _forge(tmp_path, rec), '--apply'],
                    print_fn=lambda *_: None) == 2
    assert order == []


def test_rollback_dry_run_lists_and_writes_nothing(tmp_path):
    t, _rec = _first_run(tmp_path)
    n, out = len(t['campaigns'].writes()), []
    assert _main(tmp_path, ['--rollback', str(tmp_path / 'r1.json')], t, out=out) == 0
    assert len(t['campaigns'].writes()) == n
    assert sum(1 for line in out if line.startswith('ROLLBACK  delete ')) == 6 and 'dry run' in out[-1], out


def test_rollback_never_deletes_a_row_that_now_cascades(tmp_path):
    t, _rec = _first_run(tmp_path)
    key = f'cms-critical-tire_blowout-{VIN_AZ}'
    t['campaigns'].rows[key]['sourceFleetId'] = 'f1'
    assert _main(tmp_path, ['--rollback', str(tmp_path / 'r1.json'), '--apply'], t) == 1
    assert key in t['campaigns'].rows


def test_update_never_writes_a_row_that_now_cascades(tmp_path):
    """Defence in depth: the forward UPDATE is conditioned on the fields being absent at write time."""
    t = _tables()
    _attach(tmp_path, t)
    key = f'cms-critical-tire_blowout-{VIN_AZ}'
    rows = _templates()
    rows[1] = _template('tire_blowout', REF_AZ, expr='$variable.`1401` > 2.0')

    def add_fleet(cid):
        if cid == key:
            t['campaigns'].rows[cid]['sourceFleetId'] = 'f1'
    t['campaigns'].before_write = add_fleet
    assert _attach(tmp_path, t, in_dir=_write_dir(tmp_path, rows=rows, name='c2'), record='r2.json') == 1
    assert t['campaigns'].rows[key]['collectionScheme']['conditionBasedCollectionScheme']['expression'] == \
        '$variable.`1401` > 1.0'


def test_rollback_takes_only_the_record(tmp_path, capsys):
    t, _rec = _first_run(tmp_path)
    assert _main(tmp_path, ['--rollback', str(tmp_path / 'r1.json'), '--vin', VIN_AZ, '--apply'], t) == 2
    assert 'takes only the run record' in capsys.readouterr().err


def test_record_path_outside_the_allowed_dirs_refused(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(acc.tempfile, 'gettempdir', lambda: str(tmp_path / 'tmp-only'))
    t = _tables()
    rc = _main(tmp_path, ['--in-dir', _write_dir(tmp_path), '--vin', VIN_AZ, '--apply', '--record',
                          str(tmp_path / 'elsewhere.json')], t)
    assert rc == 2 and 'outside' in capsys.readouterr().err
    assert t['campaigns'].writes() == []


@pytest.mark.parametrize('var,value,needle', [
    ('DEPLOYMENT_STAGE', "staging --apply", 'DEPLOYMENT_STAGE'),
    ('DEPLOYMENT_STAGE', "staging';echo PWNED;'", 'DEPLOYMENT_STAGE'),
    ('AWS_REGION', 'us-west-2;id', 'AWS_REGION'),
    ('AWS_PROFILE', 'x y', 'AWS_PROFILE'),
])
def test_make_target_checks_make_variables(tmp_path, var, value, needle):
    recipe = subprocess.run(['make', '-n', 'critical-campaigns', 'DEPLOYMENT_STAGE=staging', 'AWS_REGION=us-west-2',
                             f'{var}={value}'], cwd=_DEPLOYMENT, capture_output=True, text=True).stdout
    recipe = recipe[recipe.index('set -ef'):]
    proc = subprocess.run(['sh', '-c', recipe.replace('.venv/bin/python', 'echo')], cwd=tmp_path,
                          env={**os.environ, 'VINS': 'MRDN1', 'TMPDIR': str(tmp_path)}, capture_output=True, text=True)
    assert proc.returncode == 2 and needle in proc.stdout + proc.stderr, proc.stdout + proc.stderr
    assert 'PWNED' not in proc.stdout.replace(value, '')


# ── security review p439 cycle 2 suggestions ─────────────────────────────────────────────────────────────────────
def test_forward_and_rollback_share_the_vin_rule(tmp_path, capsys):
    """A VIN the rollback ID rule would refuse is refused (--vin) or skipped (--all-fwe-cars) going forward."""
    t = _tables()
    t['vehicles'].rows['SIM-AZ-0001'] = {'vehicleId': 'SIM-AZ-0001', 'vin': 'SIM-AZ-0001', 'modelManifestName': 'AZIMUTH',
                                         'dataSource': 'vehicle-telemetry'}
    _refused(tmp_path, t, capsys, 'letters and digits only', vins=('SIM-AZ-0001',))
    out = []
    assert _main(tmp_path, ['--in-dir', _write_dir(tmp_path), '--all-fwe-cars', '--apply', '--record',
                            str(tmp_path / 'r.json')], t, out=out) == 0
    assert any(line.startswith("SKIP 'SIM-AZ-0001'") for line in out), out
    assert _main(tmp_path, ['--rollback', str(tmp_path / 'r.json'), '--apply'], t) == 0  # the record it wrote undoes


def test_compiled_row_must_be_active(tmp_path, capsys):
    rows = _templates()
    rows[0]['status'] = 'RUNNING'
    _refused(tmp_path, _tables(), capsys, "is not 'ACTIVE'", in_dir=_write_dir(tmp_path, rows=rows))


def _updated_record(tmp_path):
    t = _tables()
    _attach(tmp_path, t, record='r1.json')
    rows = _templates()
    rows[1] = _template('tire_blowout', REF_AZ, expr='$variable.`1401` > 2.0')
    assert _attach(tmp_path, t, in_dir=_write_dir(tmp_path, rows=rows, name='c2'), record='r2.json') == 0
    return t, json.loads((tmp_path / 'r2.json').read_text())


@pytest.mark.parametrize('which,change,needle', [
    ('car', {'status': 'STOPPED'}, 'before status'),
    ('template', {'status': 'RUNNING'}, 'before status'),
    ('template', {'restrictToDecoderManifest': REF_MI}, 'before pin'),
    ('car', {'restrictToDecoderManifest': 'a b'}, 'before pin'),
])
def test_rollback_refuses_a_forged_status_or_pin(tmp_path, capsys, which, change, needle):
    t, rec = _updated_record(tmp_path)
    for e in rec['entries']:
        if ('#' in e['campaignId']) == (which == 'template'):
            e['before'].update(change)
    n = len(t['campaigns'].writes())
    assert _main(tmp_path, ['--rollback', _forge(tmp_path, rec), '--apply'], t) == 2
    assert needle in capsys.readouterr().err
    assert len(t['campaigns'].writes()) == n


def test_rollback_dry_run_shows_the_values_it_restores(tmp_path):
    t, _rec = _updated_record(tmp_path)
    out = []
    assert _main(tmp_path, ['--rollback', str(tmp_path / 'r2.json')], t, out=out) == 0
    text = '\n'.join(out)
    assert f'ROLLBACK  restore cms-critical-tire_blowout-{VIN_AZ}' in text
    assert '> 2.0' in text and '> 1.0' in text and 'collectionScheme:' in text, text
