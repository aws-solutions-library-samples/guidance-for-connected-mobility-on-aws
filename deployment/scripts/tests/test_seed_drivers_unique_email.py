# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""seed_drivers.py: two drivers drawing the same name still get distinct emails.

Emails are Cognito usernames; a duplicate failed `seed-driver-users` on the G15
Tokyo rehearsal (DRV-0015 and DRV-0018 both drew David Allen).
issues/2026-12-10-clean-deploy-sources-primary-stage-env/ (finding 12).
"""

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import seed_drivers  # noqa: E402


def test_first_use_keeps_the_plain_address():
    used = set()
    assert seed_drivers._unique_email("David", "Allen", 14, used) == "david.allen@example.com"


def test_collision_gets_a_driver_number_suffix():
    used = set()
    a = seed_drivers._unique_email("David", "Allen", 14, used)
    b = seed_drivers._unique_email("David", "Allen", 17, used)
    assert a != b
    assert b == "david.allen.0018@example.com"


def test_driver_user_sync_uses_the_rows_email():
    try:
        import seed_driver_users
    except ModuleNotFoundError:
        pytest.skip("seed_driver_users is not published (public mirror)")

    class DDB:
        def scan(self, **kw):
            row = lambda did, email: {"driverId": {"S": did}, "firstName": {"S": "David"},
                                      "lastName": {"S": "Allen"}, "status": {"S": "active"},
                                      **({"email": {"S": email}} if email else {})}
            return {"Items": [row("DRV-0015", "david.allen@example.com"),
                              row("DRV-0018", "david.allen.0018@example.com"),
                              row("DRV-0099", None)]}

    got = {d["driverId"]: d["email"] for d in seed_driver_users.active_drivers(DDB(), "t")}
    assert got == {"DRV-0015": "david.allen@example.com",
                   "DRV-0018": "david.allen.0018@example.com",
                   "DRV-0099": "david.allen@example.com"}
