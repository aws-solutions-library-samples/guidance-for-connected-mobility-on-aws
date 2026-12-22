# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Seeded campaigns name canonical IDs and paths only (spec 2026-12-07-vss-6-1-signal-alignment D10, T3.9 3D.2b).

After the merges an alias row carries its canonical's ID and path, and a retired ID has no row. Each campaign writer
in ``seed_decoder_and_campaign.py`` must name each canonical once and never a retired ID or a retired old path:

CM1  seed_extra_templates: a template's default ``signalsToCollect`` (every active catalog ID except UDS 901-909 and
     the OBD ranges) has each ID once and no retired ID.
CM1b That default keeps 1406 (tailgating rule) and the other IDs above 900, and leaves out UDS 905 and OBD 1013.
CM2  seed_live_campaign_template: the D8 IDs are unique and none is retired.
CM3  seed_campaign (the S3 scheme): ``signalsToCollect`` names are unique, none is a retired old path, and each is a
     decoded FQN (``_SIGNAL_FQN`` value).
"""
from __future__ import annotations

import importlib
import json
import os
import sys
from unittest.mock import MagicMock

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
_LIB = os.path.join(_SCRIPTS, "_lib")
for _p in (_SCRIPTS, _LIB):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _lib import vss_paths  # noqa: E402

_SEED_JSON = os.path.join(_SCRIPTS, "signal_catalog_seed.json")


@pytest.fixture(scope="module")
def sdc():
    """seed_decoder_and_campaign imported with boto3 stubbed (its import calls STS)."""
    mock_boto3 = MagicMock()
    mock_boto3.Session.return_value.client.return_value.get_caller_identity.return_value = {"Account": "123456789012"}
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(sys.modules, "boto3", mock_boto3)
        sys.modules.pop("seed_decoder_and_campaign", None)
        mod = importlib.import_module("seed_decoder_and_campaign")
    sys.modules.pop("seed_decoder_and_campaign", None)
    return mod


@pytest.fixture(scope="module")
def catalog():
    with open(_SEED_JSON) as fh:
        return [dict(r, status=r.get("status", "active")) for r in json.load(fh)]


@pytest.fixture(scope="module")
def retired_ids():
    return {int(k) for k in vss_paths.load_retired_ids()}


class _Table:
    def __init__(self, scan_items=()):
        self.items: list = []
        self._scan = list(scan_items)

    def put_item(self, *, Item, **_kw):
        self.items.append(dict(Item))
        return {}

    def scan(self, **_kw):
        return {"Items": list(self._scan)}


def _ddb(catalog_rows):
    catalog_tbl, campaigns_tbl = _Table(catalog_rows), _Table()
    ddb = MagicMock()
    ddb.Table.side_effect = lambda name: catalog_tbl if "signal-catalog" in name else campaigns_tbl
    return ddb, campaigns_tbl


def test_cm1_extra_templates_default_signals_are_unique_canonical_ids(sdc, catalog, retired_ids, monkeypatch):
    ddb, campaigns = _ddb([r for r in catalog if r["status"] == "active"])
    monkeypatch.setattr(sdc, "dynamodb", ddb)
    sdc.seed_extra_templates()
    defaults = [it for it in campaigns.items if "signals_to_collect" not in
                next(t for t in sdc.EXTRA_TEMPLATES if t["name"] == it["campaignName"])]
    assert defaults, "no template took the catalog default"
    for it in defaults:
        ids = [int(i) for i in it["signalsToCollect"]]
        assert len(ids) == len(set(ids)), f"{it['campaignName']}: an ID is listed twice"
        assert set(ids) & retired_ids == set(), it["campaignName"]
        assert it["signalCount"] == len(ids)


def test_cm1b_default_signals_drop_exactly_uds_and_obd(sdc, catalog, monkeypatch):
    from _lib.obd_block import is_obd_signal_id

    active = [r for r in catalog if r["status"] == "active"]
    ddb, campaigns = _ddb(active)
    monkeypatch.setattr(sdc, "dynamodb", ddb)
    sdc.seed_extra_templates()
    item = next(it for it in campaigns.items if "signals_to_collect" not in
                next(t for t in sdc.EXTRA_TEMPLATES if t["name"] == it["campaignName"]))
    ids = {int(i) for i in item["signalsToCollect"]}
    assert 1406 in ids and 1350 in ids and {1400, 1405} <= ids
    assert 905 not in ids and 1013 not in ids
    expected = {int(r["signal_id"]) for r in active
                if not 901 <= int(r["signal_id"]) <= 909 and not is_obd_signal_id(int(r["signal_id"]))}
    assert ids == expected


def test_cm2_live_template_ids_are_unique_and_not_retired(sdc, catalog, retired_ids, monkeypatch):
    ddb, campaigns = _ddb(catalog)
    monkeypatch.setattr(sdc, "dynamodb", ddb)
    sdc.seed_live_campaign_template()
    (item,) = campaigns.items
    ids = [int(i) for i in item["signalsToCollect"]]
    assert len(ids) == len(set(ids)) == len(sdc.D8_LIVE_CAMPAIGN_SIGNALS)
    assert set(ids) & retired_ids == set()


def test_cm3_s3_scheme_names_decoded_fqns_once(sdc, monkeypatch):
    s3 = MagicMock()
    monkeypatch.setattr(sdc, "s3", s3)
    sdc.seed_campaign()
    scheme = json.loads(s3.put_object.call_args.kwargs["Body"])
    names = [s["name"] for s in scheme["signalsToCollect"]]
    assert len(names) == len(set(names))
    assert set(names) & set(vss_paths.retired_old_paths()) == set()
    assert set(names) <= set(sdc._SIGNAL_FQN.values())
    assert len(names) == len(sdc._SIGNAL_FQN)
