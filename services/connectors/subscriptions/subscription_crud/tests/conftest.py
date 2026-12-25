# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Path shim so `handler` and `_lib.*` resolve as they do in the Lambda bundle.

Mirrors `services/connectors/oem1/admin_enroll_quota/tests/conftest.py`.

Extended for spec 2026-11-09-cs-data-products T3.2: adds
``SUBSCRIBER_PROFILES_TABLE_NAME`` env var and an autouse fixture that mocks
the profile lookup with a default ``fleet_platform`` category.  This keeps
existing tests green for sensitive products (e.g. telemetry-hifi-v1) that
would otherwise get 409 ``recipient_barred`` when no profile exists.

Tests that need a different profile (consumer_reporting → 409, insurer → 201,
no profile on sensitive → 409) request the ``mock_profiles`` fixture by name
and override ``get_profile.return_value`` before the handler call.
"""
import os
import sys
from unittest.mock import patch

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("DEPLOYMENT_STAGE", "staging")
os.environ.setdefault(
    "SUBSCRIBER_PROFILES_TABLE_NAME",
    "cms-staging-subscriber-profiles-us-east-1-123456789012",
)

_SUBSCRIPTIONS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _SUBSCRIPTIONS_DIR not in sys.path:
    sys.path.insert(0, _SUBSCRIPTIONS_DIR)

# Handler modules are imported package-qualified by the test files (every
# Lambda dir has a `handler.py`, so a bare import would collide), so the
# per-handler directory is deliberately not on sys.path here.


@pytest.fixture(autouse=True)
def mock_profiles():
    """Default: fleet_platform profile for the caller.

    ``fleet_platform`` is not restricted from any product, so existing tests
    that use telemetry-hifi-v1, diagnostics-v1, etc. continue to get 201.

    Tests that need a different scenario (e.g. consumer_reporting → barred)
    request this fixture by name and set ``mock_profiles.get_profile.return_value``
    before the handler call.
    """
    with patch("subscription_crud.handler._profiles") as mock_p:
        mock_p.get_profile.return_value = {"recipient_category": "fleet_platform"}
        mock_p.profiles_table_name.return_value = (
            "cms-staging-subscriber-profiles-us-east-1-123456789012"
        )
        yield mock_p
