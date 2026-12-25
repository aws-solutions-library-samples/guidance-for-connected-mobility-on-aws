# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Verify that decoderManifestId has been removed from every seed write-site (spec T2.4).

Covers five DynamoDB write-sites and the S3 collection-scheme.json write:
  1. seed_decoder_and_campaign.seed_campaigns_table()
  2. seed_decoder_and_campaign.seed_extra_templates()
  3. seed_decoder_and_campaign.seed_live_campaign_template()
  4. seed_uds_dtc_template.main()
  5. live_vehicle_campaign._campaign_item() / run()
  6. seed_decoder_and_campaign.seed_campaign()  → S3 PutObject body

Mutant detection:
  M-dm1  add decoderManifestId back to seed_campaigns_table   → test_no_decoder_manifest_id_in_put_items fails
  M-dm2  add decoderManifestId back to seed_extra_templates   → same
  M-dm3  add decoderManifestId back to seed_uds_dtc_template  → same
  M-dm4  add decoderManifestId back to live_vehicle_campaign  → same
  S3 mutation: add decoderManifestId to seed_campaign JSON    → test_no_decoder_manifest_id_in_s3_body fails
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


# ── module-level import with boto3 stubbed ─────────────────────────────────

@pytest.fixture(scope="module")
def _sdc():
    """seed_decoder_and_campaign imported with boto3 stubbed (STS call at module level)."""
    mock_boto3 = MagicMock()
    mock_boto3.Session.return_value.client.return_value.get_caller_identity.return_value = {
        "Account": "123456789012"
    }
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(sys.modules, "boto3", mock_boto3)
        sys.modules.pop("seed_decoder_and_campaign", None)
        mod = importlib.import_module("seed_decoder_and_campaign")
    sys.modules.pop("seed_decoder_and_campaign", None)
    return mod


@pytest.fixture(scope="module")
def _uds(_sdc):
    """seed_uds_dtc_template imported after seed_decoder_and_campaign is loaded."""
    mock_boto3 = MagicMock()
    mock_boto3.Session.return_value.client.return_value.get_caller_identity.return_value = {
        "Account": "123456789012"
    }
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(sys.modules, "boto3", mock_boto3)
        mp.setitem(sys.modules, "seed_decoder_and_campaign", _sdc)
        sys.modules.pop("seed_uds_dtc_template", None)
        mod = importlib.import_module("seed_uds_dtc_template")
    sys.modules.pop("seed_uds_dtc_template", None)
    return mod


@pytest.fixture(scope="module")
def _lvc():
    """live_vehicle_campaign — no boto3 at import time."""
    sys.modules.pop("live_vehicle_campaign", None)
    mod = importlib.import_module("live_vehicle_campaign")
    sys.modules.pop("live_vehicle_campaign", None)
    return mod


# ── recording infrastructure ───────────────────────────────────────────────

class _RecordingTable:
    def __init__(self, scan_items=None):
        self.items: list[dict] = []
        self._scan_items = scan_items or []

    def put_item(self, *, Item, **_kw):
        self.items.append(dict(Item))
        return {}

    def scan(self, **_kw):
        return {"Items": list(self._scan_items)}

    def query(self, **_kw):
        return {"Items": list(self._scan_items)}


def _make_mock_dynamodb(put_items: list, scan_items=None, d8_scan_items=None):
    """Return a mock dynamodb resource whose Table() routes by name."""
    catalog_tbl = _RecordingTable(scan_items=scan_items or [])
    campaigns_tbl = _RecordingTable()
    campaigns_tbl.items = put_items  # share the list

    def _table_factory(name: str):
        if "signal-catalog" in name:
            return catalog_tbl
        return campaigns_tbl

    mock_ddb = MagicMock()
    mock_ddb.Table.side_effect = _table_factory
    return mock_ddb


# Build a minimal D8 catalog used for seed_live_campaign_template + live_vehicle_campaign
def _d8_catalog():
    from d8_signals import D8_LIVE_CAMPAIGN_SIGNALS  # noqa: PLC0415
    return [{"vss_path": fqn, "signal_id": str(i + 1)} for i, fqn in enumerate(D8_LIVE_CAMPAIGN_SIGNALS)]


# ── test: no decoderManifestId in any put_item call ────────────────────────

def test_no_decoder_manifest_id_in_put_items(_sdc, _uds, _lvc, monkeypatch):
    """All five DynamoDB write-sites must produce items without decoderManifestId.

    M-dm1 (seed_campaigns_table), M-dm2 (seed_extra_templates),
    M-dm3 (seed_uds_dtc_template), M-dm4 (live_vehicle_campaign) each caught here.
    """
    put_items: list[dict] = []
    d8_catalog = _d8_catalog()

    # Minimal catalog satisfying both seed_extra_templates (needs signal_id < 900)
    # and seed_live_campaign_template (needs vss_path + signal_id for all D8 FQNs).
    mock_ddb = _make_mock_dynamodb(put_items, scan_items=d8_catalog)

    monkeypatch.setattr(_sdc, "dynamodb", mock_ddb)
    monkeypatch.setattr(_uds, "dynamodb", mock_ddb)

    # 1. seed_campaigns_table
    _sdc.seed_campaigns_table()

    # 2. seed_extra_templates
    _sdc.seed_extra_templates()

    # 3. seed_live_campaign_template
    _sdc.seed_live_campaign_template()

    # 4. seed_uds_dtc_template.main() — uses its own dynamodb reference
    # Ensure the local import inside main() can resolve seed_decoder_and_campaign.
    monkeypatch.setitem(sys.modules, "seed_decoder_and_campaign", _sdc)
    _uds.main()
    monkeypatch.delitem(sys.modules, "seed_decoder_and_campaign")

    # 5. live_vehicle_campaign.run(apply=True, session=mock_session)
    lvc_put_items: list[dict] = []
    lvc_campaigns_tbl = _RecordingTable()
    lvc_campaigns_tbl.items = lvc_put_items
    lvc_catalog_tbl = _RecordingTable(scan_items=d8_catalog)
    lvc_plan_tbl = _RecordingTable(
        scan_items=[{"vin": "TESTVIN123", "vehicleId": "v-test", "fleetId": "f-test",
                     "state": "live", "sk": "vin#TESTVIN123"}]
    )

    def _lvc_table_factory(name: str):
        if "signal-catalog" in name:
            return lvc_catalog_tbl
        if "campaigns" in name:
            return lvc_campaigns_tbl
        if "live-plan" in name:
            return lvc_plan_tbl
        return MagicMock()

    mock_lvc_ddb = MagicMock()
    mock_lvc_ddb.Table.side_effect = _lvc_table_factory
    mock_session = MagicMock()
    mock_session.resource.return_value = mock_lvc_ddb

    _lvc.run(stage="dev", apply=True, session=mock_session)

    all_items = put_items + lvc_put_items

    assert all_items, "Expected at least one put_item call; got none"

    offenders = [
        item for item in all_items if "decoderManifestId" in item
    ]
    assert offenders == [], (
        f"Found decoderManifestId in {len(offenders)} item(s): "
        + ", ".join(str(o.get("campaignId", o.get("pk", "?"))) for o in offenders)
    )


# ── test: no decoderManifestId in S3 PutObject body ───────────────────────

def test_no_decoder_manifest_id_in_s3_body(_sdc, monkeypatch):
    """seed_campaign()'s S3 PutObject body must not carry decoderManifestId.

    The JSON object written to collection-scheme.json is checked after JSON-decode.
    Skips the S3 head_bucket sanity (mocked to succeed).
    """
    s3_bodies: list[bytes] = []

    mock_s3 = MagicMock()
    mock_s3.head_bucket.return_value = {}
    mock_s3.put_object.side_effect = lambda **kw: s3_bodies.append(kw.get("Body", b""))

    monkeypatch.setattr(_sdc, "s3", mock_s3)
    _sdc.seed_campaign()

    assert s3_bodies, "seed_campaign() made no S3 PutObject call"
    scheme = json.loads(s3_bodies[0])
    assert "decoderManifestId" not in scheme, (
        f"decoderManifestId found in S3 body: {list(scheme.keys())}"
    )
