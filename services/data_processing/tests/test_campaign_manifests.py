# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""campaign_manifests: published manifests, pin checks and the legacy field (2c T5.1b, interfaces.md "Group 5")."""
from __future__ import annotations

import os
import sys

import pytest

_LAMBDA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'lambda')
if _LAMBDA not in sys.path:
    sys.path.insert(0, _LAMBDA)

import campaign_manifests as cm  # noqa: E402
from campaign_manifests import ManifestRefusal  # noqa: E402

BASE = 'cms-fleet-v3'


class FakeDecoderTable:
    """GetItem over {(pk, sk): item}; records every key read."""

    def __init__(self, items):
        self.items = items
        self.reads = []

    def get_item(self, Key):
        self.reads.append((Key['pk'], Key['sk']))
        item = self.items.get((Key['pk'], Key['sk']))
        return {'Item': item} if item is not None else {}

    def scan(self, **_kw):
        raise AssertionError('the decoder table must not be scanned')


class FakeModelTable:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def scan(self, **kw):
        self.calls.append(kw)
        if len(self.calls) > 50:
            raise AssertionError('runaway scan')
        i = kw.get('ExclusiveStartKey', {}).get('page', 0)
        resp = {'Items': list(self.pages[i])}
        if i + 1 < len(self.pages):
            resp['LastEvaluatedKey'] = {'page': i + 1}
        return resp


def _published(base, sync, signals, strings=()):
    return {
        (f'DECODER#{base}#1', 'CURRENT_BUILD'): {'syncId': sync},
        (f'DECODER#{sync}#1', 'MANIFEST'): {'signalIds': list(signals), 'stringSignalIds': list(strings)},
    }


def _model(name, ref, version='1', status='ACTIVE'):
    row = {'modelManifestName': name, 'modelManifestVersion': version, 'status': status}
    if ref is not None:
        row['decoderManifestRef'] = ref
    return row


def _staging_like():
    items = {}
    items.update(_published(BASE, f'{BASE}@aaaaaaaaaaaa', [1, 2, 66, 251], [40]))
    items.update(_published('meridian-azimuth-v1', 'meridian-azimuth-v1@bbbbbbbbbbbb', [1, 2, 66, 251, 300]))
    items.update(_published('pin-only-v1', 'pin-only-v1@cccccccccccc', [777]))
    dec = FakeDecoderTable(items)
    models = FakeModelTable([
        [_model('MERIDIAN-AZIMUTH', 'meridian-azimuth-v1')],
        [_model('MERIDIAN-WINDROSE', 'meridian-windrose-v1'), _model('CMS-FLEET-MODEL', BASE)],
    ])
    return dec, models


def test_load_reads_every_model_page_and_only_in_use_bases():
    dec, models = _staging_like()
    ctx = cm.load_manifest_context(dec, models)
    assert len(models.calls) == 2 and models.calls[1]['ExclusiveStartKey'] == {'page': 1}
    assert set(ctx.published) == {BASE, 'meridian-azimuth-v1'}
    assert ctx.published['meridian-azimuth-v1']['syncId'] == 'meridian-azimuth-v1@bbbbbbbbbbbb'
    # windrose has no pointer: read once, not published; the pin-only base is not read at load
    assert ('DECODER#meridian-windrose-v1#1', 'CURRENT_BUILD') in dec.reads
    assert not any(pk.startswith('DECODER#pin-only') for pk, _ in dec.reads)
    assert ctx.base_for_model('MERIDIAN-WINDROSE') == (None, 'meridian-windrose-v1 not published')
    assert ctx.base_for_model('MERIDIAN-AZIMUTH') == ('meridian-azimuth-v1', None)
    assert ctx.base_for_model('CMS-FLEET-MODEL') == (BASE, None)


def test_pointer_with_blank_sync_id_is_unpublished():
    items = _published(BASE, f'{BASE}@aaaaaaaaaaaa', [1])
    items[('DECODER#meridian-azimuth-v1#1', 'CURRENT_BUILD')] = {'syncId': '  '}
    ctx = cm.load_manifest_context(FakeDecoderTable(items), FakeModelTable([[_model('MERIDIAN-AZIMUTH',
                                                                                    'meridian-azimuth-v1')]]))
    assert 'meridian-azimuth-v1' not in ctx.published
    assert ctx.base_for_model('MERIDIAN-AZIMUTH') == (None, 'meridian-azimuth-v1 not published')


def test_published_pointer_without_snapshot_refuses_not_unpublished():
    items = _published(BASE, f'{BASE}@aaaaaaaaaaaa', [1])
    items[('DECODER#meridian-azimuth-v1#1', 'CURRENT_BUILD')] = {'syncId': 'meridian-azimuth-v1@bbbbbbbbbbbb'}
    with pytest.raises(ManifestRefusal) as ei:
        cm.load_manifest_context(FakeDecoderTable(items),
                                 FakeModelTable([[_model('MERIDIAN-AZIMUTH', 'meridian-azimuth-v1')]]))
    assert ei.value.code == 'MANIFEST_NO_BINARY'
    assert 'meridian-azimuth-v1@bbbbbbbbbbbb' in str(ei.value)


def test_string_signal_ids_fail_closed_signal_ids_skip_junk():
    items = _published(BASE, f'{BASE}@aaaaaaaaaaaa', [1, 'x', 2], [40])
    models = [[_model('MERIDIAN-AZIMUTH', BASE)]]  # a model must reference the base for it to load
    ctx = cm.load_manifest_context(FakeDecoderTable(items), FakeModelTable(models))
    assert ctx.published[BASE]['signalIds'] == frozenset({1, 2})
    items[(f'DECODER#{BASE}@aaaaaaaaaaaa#1', 'MANIFEST')]['stringSignalIds'] = [40, 'nope']
    with pytest.raises(ManifestRefusal) as ei:
        cm.load_manifest_context(FakeDecoderTable(items), FakeModelTable(models))
    assert ei.value.code == 'MANIFEST_NO_BINARY'
    items[(f'DECODER#{BASE}@aaaaaaaaaaaa#1', 'MANIFEST')]['stringSignalIds'] = '40'
    with pytest.raises(ManifestRefusal):
        cm.load_manifest_context(FakeDecoderTable(items), FakeModelTable(models))


@pytest.mark.parametrize('pin', [None, '', '   '])
def test_check_pin_absent(pin):
    dec, models = _staging_like()
    assert cm.load_manifest_context(dec, models).check_pin(pin) is None


@pytest.mark.parametrize('pin,code', [
    (5, 'PIN_INVALID'),
    ('meridian-azimuth-v1@bbbbbbbbbbbb', 'PIN_INVALID'),
    ('m' * 129, 'PIN_INVALID'),
    ('meridian-windrose-v1', 'PIN_NOT_PUBLISHED'),
    ('never-heard-of-it', 'PIN_NOT_PUBLISHED'),
])
def test_check_pin_refusals(pin, code):
    dec, models = _staging_like()
    ctx = cm.load_manifest_context(dec, models)
    with pytest.raises(ManifestRefusal) as ei:
        ctx.check_pin(pin)
    assert ei.value.code == code


def test_check_pin_loads_an_unreferenced_published_base_on_demand():
    dec, models = _staging_like()
    ctx = cm.load_manifest_context(dec, models)
    assert ctx.check_pin(' pin-only-v1 ') == 'pin-only-v1'
    assert ('DECODER#pin-only-v1#1', 'CURRENT_BUILD') in dec.reads
    assert ctx.validation_sets('pin-only-v1') == (frozenset({777}), frozenset())


def test_validation_sets_union_over_in_use_bases_only():
    dec, models = _staging_like()
    ctx = cm.load_manifest_context(dec, models)
    ctx.check_pin('pin-only-v1')  # loaded, but no model uses it
    assert ctx.in_use_bases() == [BASE, 'meridian-azimuth-v1']
    ids, strings = ctx.validation_sets()
    assert ids == frozenset({1, 2, 66, 251, 300})
    assert 777 not in ids
    assert strings == frozenset({40})
    assert ctx.validation_sets('meridian-azimuth-v1')[0] == frozenset({1, 2, 66, 251, 300})
    assert ctx.known_signal_ids() == frozenset({1, 2, 66, 251, 300, 777})


def test_coverage_delegates_with_published_snapshots():
    dec, models = _staging_like()
    ctx = cm.load_manifest_context(dec, models)
    cov = ctx.coverage({'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 10000}, 'signalsToCollect': [300]})
    by = {e['modelManifestName']: e for e in cov}
    assert [e['modelManifestName'] for e in cov] == ['CMS-FLEET-MODEL', 'MERIDIAN-AZIMUTH', 'MERIDIAN-WINDROSE']
    assert by['MERIDIAN-AZIMUTH']['code'] is None
    assert by['MERIDIAN-WINDROSE']['code'] == 'MANIFEST_UNRESOLVED'
    assert by['MERIDIAN-WINDROSE']['unresolvedReason'] == 'meridian-windrose-v1 not published'


# ---------------------------------------------------------------------------------------------------------------
# Retire CMS-FLEET-MODEL T6.2c (spec 2026-12-07-retire-cms-fleet-model D3 "Data-processing API", D4 "Legacy
# decoderManifestId"). RED until T7.4a: no baseline, no fallback; an unresolved model is MANIFEST_UNRESOLVED and the
# legacy field is refused whatever its value. Each test first asserts the post-T7.4a signature (no ``baseline``
# parameter), then calls with keyword arguments only.
# ---------------------------------------------------------------------------------------------------------------
import inspect  # noqa: E402

import campaign_validation  # noqa: E402

AZ = 'meridian-azimuth-v1'
WR = 'meridian-windrose-v1'


def _no_baseline_param(fn):
    params = list(inspect.signature(fn).parameters)
    assert 'baseline' not in params, f'{fn.__name__} still takes a baseline: {params}'


def _every_model_published_no_baseline():
    items = {}
    items.update(_published(AZ, f'{AZ}@bbbbbbbbbbbb', [1, 2, 66]))
    items.update(_published(WR, f'{WR}@dddddddddddd', [1, 251]))
    dec = FakeDecoderTable(items)
    models = FakeModelTable([[_model('MERIDIAN-AZIMUTH', AZ), _model('MERIDIAN-WINDROSE', WR)]])
    return dec, models


def test_retire_load_without_baseline_pointer_loads_every_active_model():
    """D3: every ACTIVE model's base loads; no cms-fleet-v3 pointer needed (today: MANIFEST_NO_BINARY)."""
    _no_baseline_param(cm.load_manifest_context)
    dec, models = _every_model_published_no_baseline()
    ctx = cm.load_manifest_context(decoder_table=dec, model_table=models)
    assert set(ctx.published) == {AZ, WR}
    assert not any(pk.startswith('DECODER#cms-fleet-v3') for pk, _ in dec.reads), dec.reads
    assert ctx.validation_sets()[0] == frozenset({1, 2, 66, 251})


def test_retire_resolve_model_base_skips_with_d3_reasons():
    """D3: any lookup that doesn't resolve is (None, reason), never the baseline."""
    _no_baseline_param(campaign_validation.resolve_model_base)
    refs = {'MERIDIAN-AZIMUTH': AZ, 'MERIDIAN-WINDROSE': WR, 'NO-REF': None}

    def r(name):
        return campaign_validation.resolve_model_base(model_name=name, model_refs=refs, published_bases={AZ})

    assert r('MERIDIAN-X') == (None, 'unknown model MERIDIAN-X')
    assert r(None) == (None, 'no model')
    assert r('  ') == (None, 'no model')
    assert r('NO-REF') == (None, 'model has no decoderManifestRef')
    assert r('MERIDIAN-WINDROSE') == (None, f'{WR} not published')
    assert r('MERIDIAN-AZIMUTH') == (AZ, None)  # control: a resolving model is unchanged


def test_retire_coverage_unpublished_ref_is_manifest_unresolved():
    """D3: coverageByModel reports MANIFEST_UNRESOLVED + unresolvedReason; no fallbackReason key, no fallback base."""
    _no_baseline_param(campaign_validation.coverage_by_model)
    manifests = {AZ: {'baseName': AZ, 'syncId': f'{AZ}@bbbbbbbbbbbb', 'signalIds': frozenset({1, 2, 66}),
                      'stringSignalIds': frozenset()}}
    content = {'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 10000}, 'signalsToCollect': [1]}
    cov = campaign_validation.coverage_by_model(
        content=content,
        models=[_model('MERIDIAN-AZIMUTH', AZ), _model('MERIDIAN-WINDROSE', WR)],
        manifests=manifests,
    )
    by = {e['modelManifestName']: e for e in cov}
    wr = by['MERIDIAN-WINDROSE']
    assert wr['code'] == 'MANIFEST_UNRESOLVED', wr
    assert wr['unresolvedReason'] == f'{WR} not published', wr
    assert wr['decoderManifest'] is None, wr
    assert 'fallbackReason' not in wr, wr
    az = by['MERIDIAN-AZIMUTH']
    assert az['code'] is None and az['decoderManifest'] == AZ and az.get('unresolvedReason') is None, az
    assert 'fallbackReason' not in az, az


def test_retire_legacy_manifest_field_refuses_cms_fleet_v3():
    """D4: any non-blank decoderManifestId is refused, cms-fleet-v3 included; no deprecated note."""
    _no_baseline_param(cm.legacy_manifest_field)
    assert cm.legacy_manifest_field(body={}) is None
    assert cm.legacy_manifest_field(body={'decoderManifestId': ' '}) is None
    for bad in ('cms-fleet-v3', 'cms-fleet-v1', AZ, 5):
        with pytest.raises(ManifestRefusal) as ei:
            cm.legacy_manifest_field(body={'decoderManifestId': bad})
        assert ei.value.code == 'MANIFEST_ID_UNSUPPORTED'
        assert 'restrictToDecoderManifest' in str(ei.value)
