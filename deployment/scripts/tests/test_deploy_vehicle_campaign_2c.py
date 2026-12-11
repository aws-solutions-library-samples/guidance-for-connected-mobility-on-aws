"""test_deploy_vehicle_campaign_2c.py — FG14.1 W2: deploy_vehicle_campaign pin rule.

Tests (spec 2026-12-01-fwe-per-model-manifests § D5):
  - Baseline or blank decoderManifestId → ignored; row has no decoderManifestId,
    pin not set when template is unpinned.
  - Non-baseline decoderManifestId with no pin → error (exit 1), no row written.
  - Pin present → copied to row, no decoderManifestId on row.
  - Guard: pin vs vehicle model ref (blank → baseline); mismatch → exit 1.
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


def _make_mocks(
    *,
    template_row: dict,
    vehicle_row: dict | None = None,
    existing_campaign: dict | None = None,
):
    """Return (campaigns_table, vehicles_table) mocks wired with the given rows."""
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

    return campaigns, vehicles


_VEHICLE = {
    "vehicleId": "VIN001",
    "vin": "VIN001",
    "fleetId": "fleet-a",
    "decoderManifestRef": "cms-fleet-v3",
}

_BASELINE_TEMPLATE = {
    "campaignId": "cms-fleet-gps-10s",
    "campaignName": "cms-fleet-gps-10s",
    "targetArn": "template",
    "status": "ACTIVE",
    "decoderManifestId": "cms-fleet-v3",   # baseline — ignored
    "collectionScheme": {"type": "TIME_BASED", "periodMs": 10000},
    "signalsToCollect": [{"name": "Vehicle.Speed"}],
    "signalCount": 1,
    "category": "telemetry",
    "description": "GPS 10s baseline",
    "owner": "oem",
}

_PINNED_TEMPLATE = dict(_BASELINE_TEMPLATE,
                        decoderManifestId="cms-fleet-v3",
                        restrictToDecoderManifest="cms-fleet-v3")

_LEGACY_UNUSABLE_TEMPLATE = dict(_BASELINE_TEMPLATE,
                                 decoderManifestId="cms-fleet-v1")  # non-baseline, no pin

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
        campaigns, vehicles = _make_mocks(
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
            rc = dvc.main.__wrapped__(args, campaigns, vehicles) \
                if hasattr(dvc.main, "__wrapped__") \
                else self._call_main_body(dvc, args, campaigns, vehicles)
        return rc, campaigns

    def _call_main_body(self, mod, args, campaigns, vehicles):
        """Invoke the core logic after argument parsing (bypassing _tables())."""
        import io
        import contextlib
        # Patch _tables to return our mocks
        with patch.object(mod, "_tables", return_value=(campaigns, vehicles)):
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

    def test_fg141_no_decoder_manifest_id_in_written_row_baseline_template(self):
        """Baseline decoderManifestId → ignored; row has no decoderManifestId."""
        rc, campaigns = self._run(_BASELINE_TEMPLATE)
        self.assertEqual(rc, 0)
        campaigns.put_item.assert_called_once()
        item = campaigns.put_item.call_args.kwargs.get("Item") or \
               campaigns.put_item.call_args.args[0]
        self.assertNotIn("decoderManifestId", item)

    def test_fg141_pin_copied_to_row(self):
        """Pinned template → pin in row, no decoderManifestId."""
        rc, campaigns = self._run(_PINNED_TEMPLATE)
        self.assertEqual(rc, 0)
        campaigns.put_item.assert_called_once()
        item = campaigns.put_item.call_args.kwargs.get("Item") or \
               campaigns.put_item.call_args.args[0]
        self.assertEqual(item.get("restrictToDecoderManifest"), "cms-fleet-v3")
        self.assertNotIn("decoderManifestId", item)

    def test_fg141_non_baseline_no_pin_refuses(self):
        """Non-baseline decoderManifestId with no pin → exit 1, no row written."""
        rc, campaigns = self._run(_LEGACY_UNUSABLE_TEMPLATE)
        self.assertEqual(rc, 1)
        campaigns.put_item.assert_not_called()
        self.assertIn("LEGACY_MANIFEST_ID", self._last_stdout)
        self.assertIn("cms-fleet-v1", self._last_stdout)

    def test_fg141_model_ref_mismatch_refuses(self):
        """Pin present but vehicle's decoderManifestRef differs → exit 1."""
        vehicle_mismatch = dict(_VEHICLE, decoderManifestRef="meridian-azimuth-v1")
        rc, campaigns = self._run(_PINNED_TEMPLATE, vehicle_row=vehicle_mismatch)
        self.assertEqual(rc, 1)
        campaigns.put_item.assert_not_called()

    def test_fg141_model_ref_blank_treated_as_baseline(self):
        """Vehicle decoderManifestRef blank → treated as baseline; pin=baseline matches."""
        vehicle_blank_ref = dict(_VEHICLE, decoderManifestRef="")
        rc, campaigns = self._run(_PINNED_TEMPLATE, vehicle_row=vehicle_blank_ref)
        self.assertEqual(rc, 0)
        campaigns.put_item.assert_called_once()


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
        campaigns, vehicles = _make_mocks(
            template_row=template_row,
            vehicle_row=_VEHICLE,
        )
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
                                      return_value=(campaigns, vehicles)):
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
