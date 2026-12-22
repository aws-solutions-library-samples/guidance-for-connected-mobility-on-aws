"""
conftest.py — extend sys.path so test modules can import from the repo root.

This mirrors the pattern used in services/connectors/oem1/conftest.py.
The repo root is added so 'from services.fleet_intelligence.<module> import ...'
resolves when running pytest from the repository root.
"""
import os
import sys
from urllib.parse import urlsplit

import pytest

# Add the repo root (four levels up from this conftest) to sys.path so that
# `from services.fleet_intelligence.provenance import ...` resolves.
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "no_default_admin_claims: opt out of the conftest default-admin-claims "
        "fixture (issue 2026-09-25-fleet-intelligence-routes-trust-caller-fleet-id). "
        "Tests that specifically exercise the fleet-scope authz gate mark themselves "
        "with this so they can set their own claim shapes.",
    )
    config.addinivalue_line(
        "markers",
        "allow_blocked_aws_attempt: the test deliberately sends a request to "
        "prove the no-real-AWS guard refuses it; don't fail it at teardown.",
    )


# ---------------------------------------------------------------------------
# Fleet-scope authz gate — default-admin-claims fixture for legacy tests
#
# Issue: 2026-09-25-fleet-intelligence-routes-trust-caller-fleet-id — every FI
# route now runs `_authorize_or_403` before dispatch, which reads Cognito
# claims from `event.requestContext.authorizer.claims`. Every pre-fix test in
# this directory constructs API Gateway proxy events without those keys, so
# without this fixture the authz check fires on empty claims and returns 403,
# masking the dispatch behaviour those tests exist to exercise.
#
# The default is platform-admin (cross-fleet) so a pre-fix test sees exactly
# the behaviour it was written against. Tests that specifically exercise the
# authz gate (test_authorization.py) opt out via `@pytest.mark.no_default_admin_claims`
# and set their own claim shapes.
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _default_admin_claims_for_legacy_tests(request, monkeypatch):
    if "no_default_admin_claims" in request.keywords:
        return

    # Patch the seam the handler uses (services.fleet_intelligence._auth.
    # claims_from_event) rather than mutating every test event dict. If the
    # event already carries claims, honour them; otherwise return an admin
    # shape so `_authorize_or_403` allows cross-fleet reads.
    try:
        from services.fleet_intelligence import _auth as _auth_module
    except ModuleNotFoundError:  # pragma: no cover
        # Repo-root import not on path yet in a rare edge case — skip; the
        # test will build its own claims.
        return

    _real = _auth_module.claims_from_event

    def _admin_default(event):
        got = _real(event) or {}
        if got:
            return got
        return {"cognito:groups": "platform-admin", **CS_TOKEN}

    monkeypatch.setattr(_auth_module, "claims_from_event", _admin_default)



# ---------------------------------------------------------------------------
# No real AWS calls from unit tests (2026-10-08, cost stage B 7.1 prep)
#
# A route-contract case in test_authorization.py patched a retired seam, so
# the handler sent a real DynamoDB Query; runs with AWS credentials passed it
# against staging. Every unit test now runs with dummy credentials and any
# request that reaches botocore's HTTP layer is refused and recorded, so a
# stub that misses its seam fails loudly instead of reaching AWS. The live
# tests (LIVE_TESTS=1) opt out; loopback endpoints pass through.
# ---------------------------------------------------------------------------
class RealAwsCallBlocked(RuntimeError):
    """Raised when a unit test lets a request reach botocore's HTTP session."""


@pytest.fixture(autouse=True)
def _no_real_aws_calls(request, monkeypatch):
    if os.environ.get("LIVE_TESTS", "0").strip() == "1":
        yield
        return

    for var in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN",
                "AWS_SECURITY_TOKEN", "AWS_CONTAINER_CREDENTIALS_FULL_URI",
                "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_WEB_IDENTITY_TOKEN_FILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", os.devnull)
    monkeypatch.setenv("AWS_CONFIG_FILE", os.devnull)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_DEFAULT_REGION", os.environ.get("AWS_DEFAULT_REGION") or "us-west-2")

    attempts: list = []
    try:
        import botocore.httpsession as _httpsession
    except ModuleNotFoundError:  # pragma: no cover - botocore absent
        yield
        return

    _real_send = _httpsession.URLLib3Session.send

    def _refuse(self, http_request, *args, **kwargs):
        # A loopback endpoint can't reach AWS; hermetic tests aim clients at a
        # dead local port on purpose (test_live_verify_scope_removed.py).
        host = (urlsplit(http_request.url).hostname or "").lower()
        if host in ("127.0.0.1", "localhost", "::1"):
            return _real_send(self, http_request, *args, **kwargs)
        attempts.append(f"{http_request.method} {http_request.url}")
        raise RealAwsCallBlocked(
            f"unit test sent a real AWS request: {http_request.method} {http_request.url}"
        )

    monkeypatch.setattr(_httpsession.URLLib3Session, "send", _refuse)
    yield
    if attempts and "allow_blocked_aws_attempt" not in request.keywords:
        pytest.fail(
            "unit test tried to reach AWS (stub the client instead): " + "; ".join(attempts),
            pytrace=False,
        )


# CS portal client pin (prompt 302): the maker grants need an ID token whose ``aud`` is the CS portal client
# (env ``CS_PORTAL_CLIENT_ID``). Test events carry ``CS_TOKEN`` by default; the pin's own tests override it.
CS_TEST_CLIENT = "cs-portal-test-client"
CS_TOKEN = {"aud": CS_TEST_CLIENT, "token_use": "id"}


@pytest.fixture(autouse=True)
def _cs_portal_client_env(monkeypatch):
    monkeypatch.setenv("CS_PORTAL_CLIENT_ID", CS_TEST_CLIENT)
