"""Handler-level test: index.py passes a non-None cognito client to fi_action_queue.route.

Fix Group G7, FG7.1 (Critical from review-g7-cycle1.md):
  Without this wiring, fi_action_queue.route receives ``cognito=None``, so
  ``_resolve_decider_names`` returns immediately with ``{}``, and every
  ``decidedByName`` in the response is ``null``.

Mutation X-FG7.1: removing ``cognito=_get_cognito()`` from the route call causes the
  assertion ``self.assertIsNotNone(captured['cognito'])`` to fail.

Run from ``modules/cms_ui/source/handlers/main_api/``::

    python3 -m pytest tests/test_fi_actions_handler_wiring.py -v
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

# ── Bootstrap: set env defaults and stub out AWS clients before importing index ──
_HANDLER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _HANDLER_DIR)

os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("REDIS_ENDPOINT", "")
os.environ.setdefault("DEPLOYMENT_STAGE", "test")
os.environ.setdefault("SAFETY_EVENTS_TABLE_NAME", "test-safety-events")
os.environ.setdefault("VEHICLES_TABLE_NAME", "test-vehicles")
os.environ.setdefault("FLEETS_TABLE_NAME", "test-fleets")
os.environ.setdefault("DASHBOARD_METRICS_CACHE_TABLE", "test-dashboard-metrics")
os.environ.setdefault("DRIVERS_TABLE_NAME", "test-drivers")
os.environ.setdefault("SERVICE_HISTORY_TABLE_NAME", "test-service-history")

_boto3_stub = MagicMock()
_boto3_stub.resource = MagicMock(return_value=MagicMock())
_boto3_stub.client = MagicMock(return_value=MagicMock())
sys.modules.setdefault("boto3", _boto3_stub)

_cache_stub = MagicMock()
_cache_stub.create_cached_dynamodb_client = MagicMock(return_value=MagicMock())
sys.modules.setdefault("cache_client", _cache_stub)

_event_catalog_stub = MagicMock()
_event_catalog_stub.enrich_event_with_catalog = MagicMock()
_event_catalog_stub.normalize_event_response = MagicMock()
sys.modules.setdefault("event_catalog_helper", _event_catalog_stub)

import index  # noqa: E402
import fi_action_queue  # noqa: E402

# ── Test event ─────────────────────────────────────────────────────────────

_TOKEN = "Bearer eyJraWQiOiJ0ZXN0In0.test-payload.test-signature"

_FI_ACTIONS_GET_EVENT = {
    "httpMethod": "GET",
    "path": "/api/v1/fleet-intelligence/actions",
    "headers": {"Authorization": _TOKEN},
    "body": None,
    "queryStringParameters": None,
    "requestContext": {
        "authorizer": {
            "claims": {
                "cognito:groups": "fleet-operator",
                "custom:fleetIds": "FLEET-A",
                "sub": "aaaabbbb-0001-4001-8001-aabbccddeeff",
                "email": "operator@example.invalid",
            }
        }
    },
}


class TestFiActionsHandlerWiring(unittest.TestCase):
    """FG7.1: index.py passes a non-None cognito client to fi_action_queue.route."""

    def test_route_receives_non_none_cognito_kwarg(self):
        """The handler passes cognito=<non-None> to fi_action_queue.route.

        Mutation X-FG7.1: drop ``cognito=_get_cognito()`` from the route call.
        The assertion below catches it: the kwarg becomes None (route's default),
        so ``_resolve_decider_names`` short-circuits and every decidedByName is null.
        """
        captured: dict = {}

        def _fake_route(**kwargs):
            captured.update(kwargs)
            return {"statusCode": 200, "body": json.dumps({
                "queueState": "no_fleets", "view": "full", "checkedAt": "2026-01-01T00:00:00Z",
                "fleetsChecked": 0, "asOf": None, "items": [], "itemsTotal": 0,
                "summary": {"pending": 0, "blocked": 0, "failed": 0, "succeeded": 0},
                "activity": [], "activityTotal": 0, "agents": [], "neverRan": [],
            })}

        with patch.object(fi_action_queue, "route", side_effect=_fake_route):
            index.handler(_FI_ACTIONS_GET_EVENT, {})

        self.assertIn("cognito", captured, "fi_action_queue.route must be called with cognito=")
        self.assertIsNotNone(
            captured["cognito"],
            "cognito kwarg must not be None — the G7 feature depends on this wiring (FG7.1)",
        )

    # ── FG7.9: client config is short and single-attempt (C1, C2, C3) ────────

    def test_cognito_config_is_short_and_single_attempt(self):
        """_COGNITO_CONFIG has short timeouts and total_max_attempts=1 (FG7.9 / W2).

        Catches:
        - C2 (read_timeout=60): assertLessEqual(read_timeout, 2) fails.
        - C3 (legacy mode or 4 retries): total_max_attempts check fails.
        C1 (drop config=_COGNITO_CONFIG from boto3.client) is caught by
        test_get_cognito_passes_cognito_config below.
        """
        import botocore.config
        cfg = index._COGNITO_CONFIG
        self.assertIsInstance(cfg, botocore.config.Config,
                              "_COGNITO_CONFIG must be a botocore Config instance")
        # One call's worst case (connect + read) must stay within COGNITO_DEADLINE_S.
        # C2b mutant sets both to 2 (sum = 4 s > COGNITO_DEADLINE_S = 2 s): fails here.
        self.assertLessEqual(
            cfg.connect_timeout + cfg.read_timeout,
            fi_action_queue.COGNITO_DEADLINE_S,
            f"connect_timeout + read_timeout must be ≤ COGNITO_DEADLINE_S "
            f"({fi_action_queue.COGNITO_DEADLINE_S} s) so one call fits within the "
            f"Cognito phase (C2b)",
        )
        # total_max_attempts=1 means one attempt, no retry (C3).
        retries = cfg.retries
        self.assertEqual(
            retries.get("total_max_attempts"), 1,
            "total_max_attempts must be 1 (no retry) so one hung call stays bounded (C3)",
        )

    def test_get_cognito_passes_cognito_config(self):
        """_get_cognito() passes _COGNITO_CONFIG to boto3.client (FG7.9 / W2 C1).

        Catches C1 (drop config=_COGNITO_CONFIG from the boto3.client call):
        without the config, botocore falls back to 60 s timeouts and legacy
        retries, undoing the timeout bounds that FG7.9 establishes.
        """
        # Force a fresh client build by resetting the module-level cache.
        saved = index._COGNITO_CLIENT
        index._COGNITO_CLIENT = None
        captured_kwargs: dict = {}

        def _spy(*args, **kwargs):
            captured_kwargs.update(kwargs)
            return MagicMock()

        try:
            # Patch index.boto3.client directly so it works regardless of which
            # boto3 stub was injected into sys.modules first.
            original_client = index.boto3.client
            index.boto3.client = _spy
            try:
                index._get_cognito()
            finally:
                index.boto3.client = original_client
        finally:
            index._COGNITO_CLIENT = saved

        self.assertIs(
            captured_kwargs.get("config"), index._COGNITO_CONFIG,
            "_get_cognito() must pass _COGNITO_CONFIG to boto3.client (C1)",
        )


if __name__ == "__main__":
    unittest.main()
