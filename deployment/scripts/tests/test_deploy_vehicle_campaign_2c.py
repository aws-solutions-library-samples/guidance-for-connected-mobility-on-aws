"""test_deploy_vehicle_campaign_2c.py — deploy_vehicle_campaign pin and manifest rules.

Tests (spec 2026-12-01-fwe-per-model-manifests § D5, as changed by
spec 2026-12-07-retire-cms-fleet-model § D2/D3/D4):
  - Blank decoderManifestId → row has no decoderManifestId; pin not set when unpinned.
  - ANY non-blank decoderManifestId with no pin (a retired base included) → LEGACY_MANIFEST_ID,
    exit 1, no row written (M18a).
  - Pin present → copied to row (supersedes a legacy value), no decoderManifestId on row.
  - The car's ref comes from its model's highest ACTIVE row, never the vehicle row (M18c);
    pin vs that ref mismatch → exit 1.
  - Unresolved manifest (each D3 reason) → exit 1, no row written, even with --force.
  - Conditional: row already exists → still runs (idempotent overwrite by design).
"""
from __future__ import annotations

import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

# Put the scripts directory on the path so we can import the module directly.
_SCRIPTS_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import deploy_vehicle_campaign as dvc  # noqa: E402


_MODEL_ROWS = [
    {"modelManifestName": "MERIDIAN-AZIMUTH", "modelManifestVersion": "1",
     "status": "RETIRED", "decoderManifestRef": "meridian-old-v1"},
    {"modelManifestName": "MERIDIAN-AZIMUTH", "modelManifestVersion": "2",
     "status": "ACTIVE", "decoderManifestRef": "meridian-azimuth-v1"},
    {"modelManifestName": "MERIDIAN-AZIMUTH", "modelManifestVersion": "3",
     "status": "DRAFT", "decoderManifestRef": "meridian-draft-v1"},
    {"modelManifestName": "MERIDIAN-WINDROSE", "modelManifestVersion": "1",
     "status": "ACTIVE", "decoderManifestRef": "meridian-windrose-v1"},
    {"modelManifestName": "MERIDIAN-NOREF", "modelManifestVersion": "1",
     "status": "ACTIVE"},
    {"modelManifestName": "MERIDIAN-UNPUB", "modelManifestVersion": "1",
     "status": "ACTIVE", "decoderManifestRef": "meridian-unpub-v1"},
    {"modelManifestName": "MERIDIAN-NOKEY", "modelManifestVersion": "1",
     "status": "ACTIVE", "decoderManifestRef": "meridian-nokey-v1"},
    {"modelManifestName": "RETIRED-MODEL", "modelManifestVersion": "1",
     "status": "RETIRED", "decoderManifestRef": "retired-base-v1"},
]

_POINTERS = {
    "meridian-azimuth-v1": {"syncId": "meridian-azimuth-v1-aaaa", "s3Key": "fwe-config/a.bin"},
    "meridian-windrose-v1": {"syncId": "meridian-windrose-v1-bbbb", "s3Key": "fwe-config/w.bin"},
    "meridian-nokey-v1": {"syncId": "meridian-nokey-v1-cccc"},
    "retired-base-v1": {"syncId": "retired-base-v1-dddd", "s3Key": "fwe-config/v3.bin"},
}


def _decoder_get_item(Key):
    pk = Key["pk"]
    assert Key["sk"] == "CURRENT_BUILD" and pk.startswith("DECODER#") and pk.endswith("#1")
    item = _POINTERS.get(pk[len("DECODER#"):-len("#1")])
    return {"Item": item} if item else {}


def _make_mocks(
    *,
    template_row: dict,
    vehicle_row: dict | None = None,
    existing_campaign: dict | None = None,
):
    """Return (campaigns, vehicles, model_manifest, decoder_manifest) mocks wired with the given rows."""
    campaigns = MagicMock()
    campaigns.name = "cms-test-campaigns"
    campaigns.scan.return_value = {"Items": [template_row]}
    # First get_item call = check existing; second = post-write verification
    _existing_resp = {"Item": existing_campaign} if existing_campaign else {}
    _verify_item = {
        "campaignId": "cms-fleet-gps-10s-VIN001",
        "targetArn": "vehicle:VIN001",
        "status": "RUNNING",
    }
    campaigns.get_item.side_effect = [_existing_resp, {"Item": _verify_item}]
    campaigns.put_item.return_value = {}

    vehicles = MagicMock()
    vehicles.name = "cms-test-storage-vehicles"
    vehicles.scan.return_value = (
        {"Items": [vehicle_row]} if vehicle_row is not None else {"Items": []}
    )

    models = MagicMock()
    models.scan.side_effect = [
        {"Items": _MODEL_ROWS[:4], "LastEvaluatedKey": {"k": 1}},
        {"Items": _MODEL_ROWS[4:]},
    ]
    decoders = MagicMock()
    decoders.get_item.side_effect = _decoder_get_item

    return campaigns, vehicles, models, decoders


_VEHICLE = {
    "vehicleId": "VIN001",
    "vin": "VIN001",
    "fleetId": "fleet-a",
    "modelManifestName": "MERIDIAN-AZIMUTH",
}

_BASELINE_TEMPLATE = {
    "campaignId": "cms-fleet-gps-10s",
    "campaignName": "cms-fleet-gps-10s",
    "targetArn": "template",
    "status": "ACTIVE",
    "collectionScheme": {"type": "TIME_BASED", "periodMs": 10000},
    "signalsToCollect": [{"name": "Vehicle.Speed"}],
    "signalCount": 1,
    "category": "telemetry",
    "description": "GPS 10s baseline",
    "owner": "oem",
}

_PINNED_TEMPLATE = dict(_BASELINE_TEMPLATE,
                        decoderManifestId="retired-base-v1",   # superseded by the pin
                        restrictToDecoderManifest="meridian-azimuth-v1")

_LEGACY_UNUSABLE_TEMPLATE = dict(_BASELINE_TEMPLATE,
                                 decoderManifestId="retired-base-v0")  # non-blank, no pin

_LEGACY_V3_TEMPLATE = dict(_BASELINE_TEMPLATE,
                           decoderManifestId="retired-base-v1")  # no exemption (M18a)

_SNF_TEMPLATE = dict(_BASELINE_TEMPLATE, collectionScheme={
    "type": "CONDITION_BASED",
    "conditionLanguageVersion": 1,
    "expression": "signal(66) < 1",
    "minimumTriggerIntervalMs": 1000,
    "dataPartitions": [
        {
            "id": "p0",
            "storageOptions": {
                "maximumSizeInBytes": 1024000,
                "storageLocation": "RAM",
                "minimumTimeToLiveInSeconds": 1800,
            },
            "uploadOptions": {"conditionLanguageVersion": 1,
                              "expression": "signal(66) < 1"},
        }
    ],
})

_SNF_EMPTY_PARTITIONS_TEMPLATE = dict(_BASELINE_TEMPLATE, collectionScheme={
    "type": "TIME_BASED",
    "periodMs": 10000,
    "dataPartitions": [],
})

_BUFFERED_MAP_TEMPLATE = dict(_BASELINE_TEMPLATE, collectionScheme={
    "type": "TIME_BASED",
    "periodMs": 10000,
    "signalOptions": {
        "Vehicle.Speed": {"maxSampleCount": 2},
    },
})

_BUFFERED_LIST_TEMPLATE = dict(_BASELINE_TEMPLATE, collectionScheme={
    "type": "TIME_BASED",
    "periodMs": 10000,
    "signalOptions": [
        {"name": "Vehicle.Speed", "maxSampleCount": 2},
    ],
})


class TestDeployVehicleCampaign2c(unittest.TestCase):

    def _run(self, template_row, vehicle_row=_VEHICLE, extra_args=None, apply=True):
        campaigns, vehicles, models, decoders = _make_mocks(
            template_row=template_row,
            vehicle_row=vehicle_row,
        )
        args = types.SimpleNamespace(
            vehicle_name="VIN001",
            template="cms-fleet-gps-10s",
            apply=apply,
            force=False,
        )
        if extra_args:
            vars(args).update(extra_args)

        env = {
            "DEPLOYMENT_STAGE": "test",
            "AWS_REGION": "us-east-1",
        }
        with patch.dict(os.environ, env):
            rc = self._call_main_body(dvc, args, (campaigns, vehicles, models, decoders))
        return rc, campaigns

    def _call_main_body(self, mod, args, tables):
        """Invoke the core logic after argument parsing (bypassing _tables())."""
        import io
        import contextlib
        # Patch _tables to return our mocks
        with patch.object(mod, "_tables", return_value=tables):
            # Reconstruct the arg namespace so p.parse_args() path is bypassed
            # by calling main() with sys.argv stubbed.
            with patch("sys.argv", ["deploy_vehicle_campaign.py",
                                    "--vehicle-name", args.vehicle_name,
                                    "--template", args.template,
                                    ] + (["--apply"] if args.apply else [])
                                    + (["--force"] if args.force else [])):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = mod.main()
        self._last_stdout = buf.getvalue()
        return rc

    def _item(self, campaigns):
        return campaigns.put_item.call_args.kwargs.get("Item") or \
            campaigns.put_item.call_args.args[0]

    def test_fg141_no_decoder_manifest_id_in_written_row(self):
        """Blank decoderManifestId, no pin → row written with no decoderManifestId and no pin."""
        rc, campaigns = self._run(_BASELINE_TEMPLATE)
        self.assertEqual(rc, 0)
        campaigns.put_item.assert_called_once()
        item = self._item(campaigns)
        self.assertNotIn("decoderManifestId", item)
        self.assertNotIn("restrictToDecoderManifest", item)

    def test_fg141_pin_copied_to_row(self):
        """Pin equal to the model's ref → pin in row, no decoderManifestId (pin supersedes it)."""
        rc, campaigns = self._run(_PINNED_TEMPLATE)
        self.assertEqual(rc, 0)
        campaigns.put_item.assert_called_once()
        item = self._item(campaigns)
        self.assertEqual(item.get("restrictToDecoderManifest"), "meridian-azimuth-v1")
        self.assertNotIn("decoderManifestId", item)

    def test_fg141_non_blank_legacy_no_pin_refuses(self):
        """Non-blank decoderManifestId with no pin → exit 1, no row written."""
        rc, campaigns = self._run(_LEGACY_UNUSABLE_TEMPLATE)
        self.assertEqual(rc, 1)
        campaigns.put_item.assert_not_called()
        self.assertIn("LEGACY_MANIFEST_ID", self._last_stdout)
        self.assertIn("retired-base-v0", self._last_stdout)

    def test_m18a_legacy_retired_base_no_pin_refuses(self):
        """Retire D4 (M18a): a retired base has no exemption; LEGACY_MANIFEST_ID, no write."""
        rc, campaigns = self._run(_LEGACY_V3_TEMPLATE)
        self.assertEqual(rc, 1)
        campaigns.put_item.assert_not_called()
        self.assertIn("LEGACY_MANIFEST_ID: retired-base-v1", self._last_stdout)

    def test_pin_mismatch_with_model_ref_refuses(self):
        """Pin names another model's base → exit 1, no write."""
        vehicle = dict(_VEHICLE, modelManifestName="MERIDIAN-WINDROSE")
        rc, campaigns = self._run(_PINNED_TEMPLATE, vehicle_row=vehicle)
        self.assertEqual(rc, 1)
        campaigns.put_item.assert_not_called()
        self.assertIn("meridian-windrose-v1", self._last_stdout)

    def test_m18c_vehicle_row_ref_is_never_read(self):
        """Retire D2 (M18c): a decoderManifestRef on the vehicle row is ignored; the model's wins.

        The row says windrose (would mismatch the azimuth pin); the model resolves azimuth → writes.
        A row saying azimuth on a WINDROSE car must refuse.
        """
        lying = dict(_VEHICLE, decoderManifestRef="meridian-windrose-v1")
        rc, campaigns = self._run(_PINNED_TEMPLATE, vehicle_row=lying)
        self.assertEqual(rc, 0, self._last_stdout)
        campaigns.put_item.assert_called_once()
        lying2 = dict(_VEHICLE, modelManifestName="MERIDIAN-WINDROSE",
                      decoderManifestRef="meridian-azimuth-v1")
        rc, campaigns = self._run(_PINNED_TEMPLATE, vehicle_row=lying2)
        self.assertEqual(rc, 1)
        campaigns.put_item.assert_not_called()

    def test_unresolved_car_refused_with_d3_reason(self):
        """Each D3 reason → exit 1, NOT_SENT naming the reason, no write, even with --force."""
        cases = [
            ({"modelManifestName": ""}, "no model"),
            ({"modelManifestName": "MERIDIAN-NOPE"}, "unknown model MERIDIAN-NOPE"),
            ({"modelManifestName": "RETIRED-MODEL"}, "unknown model RETIRED-MODEL"),
            ({"modelManifestName": "MERIDIAN-NOREF"}, "model has no decoderManifestRef"),
            ({"modelManifestName": "MERIDIAN-UNPUB"}, "meridian-unpub-v1 not published"),
            ({"modelManifestName": "MERIDIAN-NOKEY"}, "pointer has no s3Key"),
        ]
        for patch_, reason in cases:
            for force in (False, True):
                with self.subTest(reason=reason, force=force):
                    vehicle = dict(_VEHICLE, **patch_)
                    rc, campaigns = self._run(_BASELINE_TEMPLATE, vehicle_row=vehicle,
                                              extra_args={"force": force})
                    self.assertEqual(rc, 1)
                    campaigns.put_item.assert_not_called()
                    self.assertIn(f"NOT_SENT: {reason}", self._last_stdout)

    def test_highest_active_row_wins_across_pages(self):
        """The ACTIVE row is found on the first scan page; DRAFT v3 and RETIRED v1 are ignored."""
        rc, campaigns = self._run(_BASELINE_TEMPLATE)
        self.assertEqual(rc, 0)
        self.assertIn("modelRef=meridian-azimuth-v1", self._last_stdout)


class TestDeployVehicleCampaignSnfGuard(unittest.TestCase):
    """deploy_vehicle_campaign refuses S&F, buffered, and malformed templates.

    Warning 5 fix (review g11 cycle 1): the script is an assignment writer
    (spec D4); it must refuse templates that require the data-processing
    /api/v1/campaigns/assign route.

    S&F rule: collectionScheme.dataPartitions key PRESENT (regardless of value).

    Mutations caught:
      P1 drop the S&F refusal → test_snf_template_refuses fails.
      P2 drop the buffer refusal → test_buffered_map_template_refuses fails.
      P3 move refusal after put_item → test_snf_template_refuses / test_buffered_*_refuses fail.
      P4 treat [] as not S&F → test_snf_empty_partitions_refuses fails.
    """

    def _run_guard(self, template_row, apply=True):
        tables = _make_mocks(
            template_row=template_row,
            vehicle_row=_VEHICLE,
        )
        campaigns = tables[0]
        env = {"DEPLOYMENT_STAGE": "test", "AWS_REGION": "us-east-1"}
        with patch.dict(os.environ, env):
            with patch("sys.argv", [
                "deploy_vehicle_campaign.py",
                "--vehicle-name", "VIN001",
                "--template", "cms-fleet-gps-10s",
            ] + (["--apply"] if apply else [])):
                buf = __import__("io").StringIO()
                with __import__("contextlib").redirect_stdout(buf):
                    with patch.object(dvc, "_tables",
                                      return_value=tables):
                        rc = dvc.main()
        return rc, campaigns, buf.getvalue()

    def test_snf_template_refuses(self):
        """S&F template (dataPartitions with one partition) → rc 1, no put_item."""
        rc, campaigns, out = self._run_guard(_SNF_TEMPLATE)
        self.assertEqual(rc, 1)
        campaigns.put_item.assert_not_called()
        self.assertIn("ERROR", out)
        self.assertIn("assign", out)

    def test_snf_empty_partitions_refuses(self):
        """dataPartitions: [] — key present → rc 1, no put_item."""
        rc, campaigns, out = self._run_guard(_SNF_EMPTY_PARTITIONS_TEMPLATE)
        self.assertEqual(rc, 1)
        campaigns.put_item.assert_not_called()

    def test_string_scheme_refuses_before_any_read(self):
        """collectionScheme a string → rc 1, no put_item, no exception (review g11 c2, mutant D3)."""
        tpl = dict(_SNF_TEMPLATE, collectionScheme="TIME_BASED")
        rc, campaigns, out = self._run_guard(tpl)
        self.assertEqual(rc, 1)
        campaigns.put_item.assert_not_called()
        self.assertIn("not a dict", out)

    def test_null_scheme_refuses(self):
        """collectionScheme present but None → rc 1, no put_item (review g11 c2, mutant D7)."""
        tpl = dict(_SNF_TEMPLATE, collectionScheme=None)
        rc, campaigns, out = self._run_guard(tpl)
        self.assertEqual(rc, 1)
        campaigns.put_item.assert_not_called()
        self.assertIn("not a dict", out)

    def test_buffered_map_template_refuses(self):
        """signalOptions as map with maxSampleCount=2 → rc 1, no put_item."""
        rc, campaigns, out = self._run_guard(_BUFFERED_MAP_TEMPLATE)
        self.assertEqual(rc, 1)
        campaigns.put_item.assert_not_called()
        self.assertIn("ERROR", out)

    def test_buffered_list_template_refuses(self):
        """signalOptions as list with maxSampleCount=2 → rc 1, no put_item."""
        rc, campaigns, out = self._run_guard(_BUFFERED_LIST_TEMPLATE)
        self.assertEqual(rc, 1)
        campaigns.put_item.assert_not_called()

    def test_plain_template_still_writes(self):
        """Plain time-based template (no partitions, no buffer) → rc 0, row written."""
        rc, campaigns, out = self._run_guard(_BASELINE_TEMPLATE)
        self.assertEqual(rc, 0)
        campaigns.put_item.assert_called_once()

    def test_snf_template_refuses_dry_run(self):
        """S&F refusal fires in dry-run mode too — no --apply needed to catch it."""
        rc, campaigns, out = self._run_guard(_SNF_TEMPLATE, apply=False)
        self.assertEqual(rc, 1)
        campaigns.put_item.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
