# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""GET /decoder-manifests reads every page (2c T5.0, review g2 W9).

The list Scan filters on ``begins_with(sk, 'DECODER#')``. Once the T8 seed writes ~1,900 per-model
``SIGNAL_DECODER#`` rows (~1 MB), a manifest's metadata item can sit on a later page; a one-page read
drops it without an error.
"""
from __future__ import annotations

import json
import os
import sys
from unittest.mock import patch

LAMBDA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'lambda'))
if LAMBDA_DIR not in sys.path:
    sys.path.insert(0, LAMBDA_DIR)

with patch.dict(os.environ, {
    'SIGNAL_CATALOG_TABLE': 'test-signal-catalog',
    'DATA_SOURCE_CONFIGS_TABLE': 'test-data-sources',
    'MANIFESTS_BUCKET': 'test-manifests',
    'CAMPAIGNS_TABLE': 'test-campaigns',
    'DEPLOYMENT_STAGE': 'test',
    'AWS_DEFAULT_REGION': os.environ.get('AWS_DEFAULT_REGION', 'us-west-2'),
}):
    import data_processing_api as api


class _PagedDecoderTable:
    """Scan fake: serves ``pages`` in order, keyed by ExclusiveStartKey; refuses a runaway loop."""

    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def scan(self, **kwargs):
        self.calls.append(kwargs)
        if len(self.calls) > 20:
            raise AssertionError('scan called more than 20 times (cursor not advancing?)')
        idx = 0 if 'ExclusiveStartKey' not in kwargs else kwargs['ExclusiveStartKey']['page']
        resp = {'Items': list(self.pages[idx])}
        if idx + 1 < len(self.pages):
            resp['LastEvaluatedKey'] = {'page': idx + 1}
        return resp


def _list(table):
    with patch.object(api, 'decoder_table', table):
        resp = api.get_decoder_manifests({'path': '/decoder-manifests', 'queryStringParameters': None})
    return resp['statusCode'], json.loads(resp['body'])


def test_list_follows_last_evaluated_key_to_a_manifest_on_page_three():
    table = _PagedDecoderTable([
        [{'decoderManifestName': 'retired-base-v1', 'status': 'ACTIVE'}],
        [],  # a page of filtered-out SIGNAL_DECODER# rows returns no items
        [{'decoderManifestName': 'meridian-azimuth-v1', 'status': 'ACTIVE'}],
    ])
    status, body = _list(table)
    assert status == 200
    assert [m['decoderManifestName'] for m in body['decoderManifests']] == ['retired-base-v1', 'meridian-azimuth-v1']
    assert body['count'] == 2
    assert len(table.calls) == 3
    # Every page keeps the same filter; only the cursor changes.
    assert all(c['FilterExpression'] == 'begins_with(sk, :prefix)' for c in table.calls)
    assert all(c['ExpressionAttributeValues'] == {':prefix': 'DECODER#'} for c in table.calls)
    assert [c.get('ExclusiveStartKey') for c in table.calls] == [None, {'page': 1}, {'page': 2}]


def test_list_single_page_unchanged():
    table = _PagedDecoderTable([[{'decoderManifestName': 'retired-base-v1'}]])
    status, body = _list(table)
    assert status == 200
    assert body == {'decoderManifests': [{'decoderManifestName': 'retired-base-v1'}], 'count': 1}
    assert len(table.calls) == 1


# --- Group 5 shared helpers (architect): catalog IDs and the ManifestRefusal response --------------------------


class _PagedCatalog:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def scan(self, **kwargs):
        self.calls.append(kwargs)
        if len(self.calls) > 20:
            raise AssertionError('runaway scan')
        i = kwargs.get('ExclusiveStartKey', {}).get('page', 0)
        resp = {'Items': list(self.pages[i])}
        if i + 1 < len(self.pages):
            resp['LastEvaluatedKey'] = {'page': i + 1}
        return resp


def test_catalog_signal_ids_reads_every_page_and_skips_junk():
    from decimal import Decimal
    cat = _PagedCatalog([[{'signal_id': Decimal(1)}, {'other': 1}], [{'signal_id': '251'}, {'signal_id': 'x'}]])
    with patch.object(api, 'signal_catalog_table', cat):
        assert api._catalog_signal_ids() == frozenset({1, 251})
    assert len(cat.calls) == 2 and all(c['ProjectionExpression'] == 'signal_id' for c in cat.calls)


def test_manifest_refusal_response_shape():
    exc = api.campaign_manifests.ManifestRefusal('PIN_NOT_PUBLISHED', "restrictToDecoderManifest 'x' is not published")
    resp = api._manifest_refusal_response(exc)
    assert resp['statusCode'] == 400
    assert json.loads(resp['body']) == {
        'error': "restrictToDecoderManifest 'x' is not published",
        'errors': [{'code': 'PIN_NOT_PUBLISHED', 'message': "restrictToDecoderManifest 'x' is not published"}],
    }
