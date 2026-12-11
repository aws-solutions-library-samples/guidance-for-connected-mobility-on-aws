"""Tests for script_principal — real-IAM-principal attribution in operator scripts.

Security review of Groups 5-7, Warning 2: force_event.py and reinject_demo_dtcs.py
invoke the simulation Lambda directly, synthesising requestContext.authorizer.claims
to self-authorize. Both hardcoded an email naming the SCRIPT
(operator@force_event.py), and the simulation Lambda records that as issuedBy — so
every script-injected fault was attributed to a tool rather than a human. CloudTrail
held the real actor; the application's audit tables did not.

Spec: 2026-09-29-dtc-clear-and-injection-truth-model § Fix Group 17.
"""
from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock, patch

import pytest

_SCRIPTS = os.path.join(os.path.dirname(__file__), "..")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import script_principal  # noqa: E402


@pytest.fixture(autouse=True)
def _clear_cache():
    """real_caller_identity is lru_cached; clear between tests."""
    script_principal.real_caller_identity.cache_clear()
    yield
    script_principal.real_caller_identity.cache_clear()


# ── Attribution resolution ────────────────────────────────────────────────────

def test_explicit_env_var_wins():
    with patch.dict(os.environ, {"CMS_SCRIPT_OPERATOR": "opalias"}, clear=False):
        assert script_principal.real_caller_identity() == "opalias"


def test_assumed_role_arn_yields_session_name():
    fake = MagicMock()
    fake.get_caller_identity.return_value = {
        "Arn": "arn:aws:sts::123456789012:assumed-role/Admin/opalias-session"
    }
    with patch.dict(os.environ, {"CMS_SCRIPT_OPERATOR": ""}, clear=False), \
         patch.object(script_principal.boto3, "client", return_value=fake):
        assert script_principal.real_caller_identity() == "opalias-session"


def test_iam_user_arn_yields_user_name():
    fake = MagicMock()
    fake.get_caller_identity.return_value = {
        "Arn": "arn:aws:iam::123456789012:user/opalias"
    }
    with patch.dict(os.environ, {"CMS_SCRIPT_OPERATOR": ""}, clear=False), \
         patch.object(script_principal.boto3, "client", return_value=fake):
        assert script_principal.real_caller_identity() == "opalias"


def test_sts_failure_never_raises():
    """An attribution helper must not be able to fail an injection."""
    with patch.dict(os.environ, {"CMS_SCRIPT_OPERATOR": ""}, clear=False), \
         patch.object(script_principal.boto3, "client",
                      side_effect=RuntimeError("no credentials")):
        assert script_principal.real_caller_identity() == "unknown-principal"


# ── The claims block the scripts actually send ────────────────────────────────

def test_claims_email_carries_the_real_principal_not_just_the_script():
    """This is the property Warning 2 was about.

    The old value was 'operator@force_event.py' — a constant naming the tool. The
    new value must contain the resolved principal, so issuedBy identifies the human.
    A regression to a script-only constant fails here.
    """
    with patch.dict(os.environ, {"CMS_SCRIPT_OPERATOR": "opalias"}, clear=False):
        claims = script_principal.script_claims("force_event")

    assert "opalias" in claims["email"], (
        f"claims email must carry the real principal, got {claims['email']!r}"
    )
    assert "force_event" in claims["email"], "claims email should still name the tool"
    assert claims["email"] != "operator@force_event.py"
    assert "opalias" in claims["sub"]


def test_claims_shape_matches_what_the_authorizer_would_supply():
    with patch.dict(os.environ, {"CMS_SCRIPT_OPERATOR": "op"}, clear=False):
        claims = script_principal.script_claims("reinject_demo_dtcs")
    assert set(claims) == {"cognito:groups", "custom:fleetIds", "email", "sub"}
    assert claims["cognito:groups"] == "platform-admin"


def test_both_scripts_use_the_helper_rather_than_a_hardcoded_email():
    """Source-level guard: the drift this test prevents is a future edit
    reintroducing a constant email, which no behavioural test would catch because
    neither script is unit-tested end to end.
    """
    for name in ("force_event.py", "reinject_demo_dtcs.py"):
        src = open(os.path.join(_SCRIPTS, name)).read()
        assert "script_claims(" in src, f"{name} must build claims via script_claims()"
        assert f'"operator@{name}"' not in src, (
            f"{name} still carries the hardcoded script-only email that Warning 2 found"
        )
