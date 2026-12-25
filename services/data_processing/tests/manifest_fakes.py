# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Shared fakes for the 2c Group 5 route tests: a ManifestContext built through the REAL loader.

Use:  ctx_tables = fake_manifest_tables({'meridian-zephyr-v1': [1, 2, 66], 'meridian-azimuth-v1': [1, 66, 251]},
                                        models=[model('MERIDIAN-AZIMUTH', 'meridian-azimuth-v1')])
      patch.object(api, 'decoder_table', ctx_tables.decoder), patch.object(api, 'model_manifest_table', ctx_tables.models)
so the route's own ``_manifest_context()`` runs ``campaign_manifests.load_manifest_context`` on these fakes.
"""
from __future__ import annotations

from types import SimpleNamespace


def model(name, ref, version='1', status='ACTIVE'):
    row = {'modelManifestName': name, 'modelManifestVersion': version, 'status': status}
    if ref is not None:
        row['decoderManifestRef'] = ref
    return row


def sync_id_for(base: str) -> str:
    return f'{base}@{(sum(map(ord, base)) * 7919) % (16 ** 12):012x}'


class FakeDecoderTable:
    """GetItem/Query over {(pk, sk): item}. Records reads; refuses Scan unless a list response is configured."""

    def __init__(self, items, scan_items=None):
        self.items = items
        self.scan_items = scan_items
        self.reads = []

    def get_item(self, Key, **_kw):
        self.reads.append((Key['pk'], Key['sk']))
        item = self.items.get((Key['pk'], Key['sk']))
        return {'Item': dict(item)} if item is not None else {}

    def scan(self, **_kw):
        if self.scan_items is None:
            raise AssertionError('decoder table scanned by a campaign route')
        return {'Items': list(self.scan_items)}


class FakeModelTable:
    def __init__(self, rows):
        self.rows = rows
        self.scans = 0

    def scan(self, **_kw):
        self.scans += 1
        return {'Items': [dict(r) for r in self.rows]}


def fake_manifest_tables(published: dict, models=(), string_ids: dict | None = None):
    """published: base -> signal IDs (each gets a pointer and a MANIFEST snapshot). string_ids: base -> IDs."""
    items = {}
    for base, sigs in published.items():
        sid = sync_id_for(base)
        items[(f'DECODER#{base}#1', 'CURRENT_BUILD')] = {'syncId': sid}
        items[(f'DECODER#{sid}#1', 'MANIFEST')] = {
            'signalIds': list(sigs), 'stringSignalIds': list((string_ids or {}).get(base, [])),
        }
    return SimpleNamespace(decoder=FakeDecoderTable(items), models=FakeModelTable(list(models)))


class RaisingVehiclesTable:
    """Spec D5: no campaign route scans the vehicles table. Patch it in; any scan fails the test."""

    def __init__(self, items=None):
        self.items = items or {}
        self.gets = []

    def scan(self, **_kw):
        raise AssertionError('vehicles table scanned')

    def get_item(self, Key, **_kw):
        self.gets.append(Key)
        item = self.items.get(Key.get('vehicleId'))
        return {'Item': dict(item)} if item is not None else {}
