import os
import sys

_SUBSCRIPTIONS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _SUBSCRIPTIONS_DIR not in sys.path:
    sys.path.insert(0, _SUBSCRIPTIONS_DIR)


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _cs_portal_client_id_env(monkeypatch):
    """Prompt 302: operator grants need ``aud`` == env ``CS_PORTAL_CLIENT_ID``."""
    monkeypatch.setenv("CS_PORTAL_CLIENT_ID", "cs-portal-test-client")
