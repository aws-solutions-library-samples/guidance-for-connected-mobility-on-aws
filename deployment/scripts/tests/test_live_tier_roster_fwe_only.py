# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Red tests for FleetWise-only roster behavior — vehicle-data-consistency task 1.6.

Review Cycle 2 change (F2.2)
----------------------------
Both original 1.6 roster tests deleted per "one file per behaviour":

* test_roster_assigns_fwe_mode — checked ROSTER_DRIVE_MODE constant only, not what
  the roster writes.  Replaced by test_roster_add_path_fwe.py's three-car add-loop test
  which runs the main loop and inspects the written plan row.

* test_roster_skips_without_live_campaign — used liveCampaignId on the vehicle dict
  (an invented field) instead of the shared covers_vin rule with the real campaigns
  table (VIN/fleet/all targets).  Replaced by test_roster_add_path_fwe.py's
  test_campaign_check_uses_vin_fleet_and_all.

Existing tests in test_live_tier_roster.py, test_live_tier_roster_eligibility.py,
test_live_tier_roster_dnd_recalls.py and test_live_tier_roster_resume.py are
unchanged; this file is now empty of test functions (kept for git history).
"""
from __future__ import annotations
