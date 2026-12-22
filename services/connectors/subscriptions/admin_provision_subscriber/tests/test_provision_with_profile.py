# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for admin_provision_subscriber additions — spec 2026-11-09-cs-data-products T3.2.

Coverage:
  * valid label + recipient_category in body → put_profile called with the new sub.
  * invalid label → 400 BEFORE any Cognito call.
  * invalid recipient_category → 400 BEFORE any Cognito call.
  * email-shaped label → 400 BEFORE any Cognito call.
  * label without recipient_category → 400.
  * recipient_category without label → 400.
  * no label/recipient_category in body → 201, put_profile NOT called.
  * Cognito failure after validation → put_profile NOT called (ordering guard).

Mutation notes:
  M1. provision writes profile BEFORE any validation:
      ``test_invalid_label_rejected_before_cognito_call`` — if put_profile is called
      before _validate_body raises, the mock.assert_not_called() fails. ✓
  M2. provision writes profile BEFORE Cognito user creation:
      ``test_profile_not_written_when_cognito_fails`` — if put_profile is called even
      when AdminCreateUser raises, mock.assert_not_called() fails. ✓
"""
from __future__ import annotations

import json
import os
import sys

import pytest
from botocore.exceptions import ClientError
from unittest.mock import MagicMock, patch, call

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("USER_POOL_ID", "eu-west-1_TESTFAKE0")
os.environ.setdefault("DEPLOYMENT_STAGE", "staging")
os.environ.setdefault(
    "SUBSCRIBER_PROFILES_TABLE_NAME",
    "cms-staging-subscriber-profiles-us-east-1-123456789012",
)

_SUBSCRIPTIONS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _SUBSCRIPTIONS_DIR not in sys.path:
    sys.path.insert(0, _SUBSCRIPTIONS_DIR)

from admin_provision_subscriber import handler as h  # noqa: E402

_EMAIL = "bob@example.com"
_OPERATOR_SUB = "operator-sub-profile-test"
_NEW_USER_SUB = "new-user-sub-0001"
_POOL_ID = "eu-west-1_TESTFAKE0"


def _event(*, email=_EMAIL, groups=("connected-services",), sub=_OPERATOR_SUB,
           label=None, recipient_category=None):
    body: dict = {"email": email}
    if label is not None:
        body["label"] = label
    if recipient_category is not None:
        body["recipient_category"] = recipient_category
    return {
        "body": json.dumps(body),
        "requestContext": {
            "authorizer": {
                "claims": {
                    "sub": sub,
                    "cognito:groups": ",".join(groups),
                    "aud": "cs-portal-test-client",
                    "token_use": "id",
                }
            }
        },
    }


def _cognito_mock(*, sub=_NEW_USER_SUB, raise_username_exists=False,
                  create_raises=None):
    """Return a Cognito client mock that simulates a successful provision."""
    client = MagicMock()
    if create_raises is not None:
        client.admin_create_user.side_effect = create_raises
    else:
        client.admin_create_user.return_value = {
            "User": {"Username": _EMAIL, "Attributes": [{"Name": "sub", "Value": sub}]}
        }
    client.admin_add_user_to_group.return_value = {}
    client.admin_update_user_attributes.return_value = {}
    client.admin_get_user.return_value = {
        "Username": _EMAIL,
        "UserStatus": "FORCE_CHANGE_PASSWORD",
        "Enabled": True,
        "UserAttributes": [
            {"Name": "sub", "Value": sub},
            {"Name": "email", "Value": _EMAIL},
        ],
    }
    return client


def _body(resp) -> dict:
    return json.loads(resp["body"])


# ---------------------------------------------------------------------------
# Happy path — profile written
# ---------------------------------------------------------------------------


class TestProvisionWithProfile:
    def test_valid_label_and_category_writes_profile(self):
        cog = _cognito_mock()
        with patch.object(h, "_get_cognito_client", return_value=cog), \
             patch.object(h, "_profiles") as mock_profiles, \
             patch.object(h, "_get_ddb_client", return_value=MagicMock()):
            mock_profiles.profiles_table_name.return_value = (
                "cms-staging-subscriber-profiles-us-east-1-123456789012"
            )
            resp = h.provision_handler(
                _event(label="Acme Insurer", recipient_category="insurer"), None
            )

        assert resp["statusCode"] == 201, _body(resp)
        mock_profiles.put_profile.assert_called_once()
        call_kwargs = mock_profiles.put_profile.call_args.kwargs
        assert call_kwargs["consumer_id"] == _NEW_USER_SUB
        assert call_kwargs["label"] == "Acme Insurer"
        assert call_kwargs["recipient_category"] == "insurer"

    def test_profile_consumer_id_is_the_new_sub_not_the_operator(self):
        """The profile's consumer_id must be the new subscriber's sub, not the operator's."""
        cog = _cognito_mock(sub=_NEW_USER_SUB)
        with patch.object(h, "_get_cognito_client", return_value=cog), \
             patch.object(h, "_profiles") as mock_profiles, \
             patch.object(h, "_get_ddb_client", return_value=MagicMock()):
            mock_profiles.profiles_table_name.return_value = "test-table"
            resp = h.provision_handler(
                _event(label="Fleet Corp", recipient_category="fleet_platform"), None
            )

        assert resp["statusCode"] == 201
        call_kwargs = mock_profiles.put_profile.call_args.kwargs
        assert call_kwargs["consumer_id"] == _NEW_USER_SUB
        assert call_kwargs["consumer_id"] != _OPERATOR_SUB

    def test_no_label_no_category_does_not_write_profile(self):
        cog = _cognito_mock()
        with patch.object(h, "_get_cognito_client", return_value=cog), \
             patch.object(h, "_profiles") as mock_profiles, \
             patch.object(h, "_get_ddb_client", return_value=MagicMock()):
            resp = h.provision_handler(_event(), None)

        assert resp["statusCode"] == 201, _body(resp)
        mock_profiles.put_profile.assert_not_called()


# ---------------------------------------------------------------------------
# 400 — invalid values rejected BEFORE any Cognito call
# ---------------------------------------------------------------------------


class TestInvalidProfileInputsRejectedBefore400:
    def test_invalid_label_rejected_before_cognito_call(self):
        """Bad label → 400 and NO Cognito call (validation precedes I/O)."""
        cog = _cognito_mock()
        with patch.object(h, "_get_cognito_client", return_value=cog), \
             patch.object(h, "_profiles") as mock_profiles:
            resp = h.provision_handler(
                _event(label="Bad<Label>", recipient_category="insurer"), None
            )

        assert resp["statusCode"] == 400, _body(resp)
        assert "pattern" in _body(resp)["error"] or "email" in _body(resp)["error"] \
               or "label" in _body(resp)["error"]
        cog.admin_create_user.assert_not_called()
        mock_profiles.put_profile.assert_not_called()

    def test_email_shaped_label_rejected_before_cognito_call(self):
        cog = _cognito_mock()
        with patch.object(h, "_get_cognito_client", return_value=cog), \
             patch.object(h, "_profiles") as mock_profiles:
            resp = h.provision_handler(
                _event(label="alice@internal.com", recipient_category="insurer"), None
            )

        assert resp["statusCode"] == 400
        assert "email" in _body(resp)["error"]
        cog.admin_create_user.assert_not_called()
        mock_profiles.put_profile.assert_not_called()

    def test_invalid_recipient_category_rejected_before_cognito_call(self):
        cog = _cognito_mock()
        with patch.object(h, "_get_cognito_client", return_value=cog), \
             patch.object(h, "_profiles") as mock_profiles:
            resp = h.provision_handler(
                _event(label="Good Label", recipient_category="unknown_cat"), None
            )

        assert resp["statusCode"] == 400
        assert "unknown recipient_category" in _body(resp)["error"]
        cog.admin_create_user.assert_not_called()
        mock_profiles.put_profile.assert_not_called()

    def test_label_without_recipient_category_rejected(self):
        cog = _cognito_mock()
        with patch.object(h, "_get_cognito_client", return_value=cog), \
             patch.object(h, "_profiles") as mock_profiles:
            resp = h.provision_handler(_event(label="Acme Corp"), None)

        assert resp["statusCode"] == 400
        assert "together" in _body(resp)["error"] or "both" in _body(resp)["error"]
        cog.admin_create_user.assert_not_called()
        mock_profiles.put_profile.assert_not_called()

    def test_recipient_category_without_label_rejected(self):
        cog = _cognito_mock()
        with patch.object(h, "_get_cognito_client", return_value=cog), \
             patch.object(h, "_profiles") as mock_profiles:
            resp = h.provision_handler(_event(recipient_category="insurer"), None)

        assert resp["statusCode"] == 400
        cog.admin_create_user.assert_not_called()
        mock_profiles.put_profile.assert_not_called()


# ---------------------------------------------------------------------------
# Ordering guard: profile NOT written when Cognito fails
# ---------------------------------------------------------------------------


class TestProfileNotWrittenWhenCognitoFails:
    def test_profile_not_written_when_admin_create_user_raises(self):
        """If Cognito create fails, the profile write must NOT happen.

        This is the mutation check for 'provision writes profile before validating'
        (M2): if put_profile is called before the Cognito error, it would be called
        here even though admin_create_user raised. The test would fail.
        """
        cognito_error = ClientError(
            {"Error": {"Code": "TooManyRequestsException", "Message": "Too many"}},
            "AdminCreateUser",
        )
        cog = _cognito_mock(create_raises=cognito_error)
        with patch.object(h, "_get_cognito_client", return_value=cog), \
             patch.object(h, "_profiles") as mock_profiles:
            resp = h.provision_handler(
                _event(label="Good Corp", recipient_category="fleet_platform"), None
            )

        assert resp["statusCode"] == 500
        mock_profiles.put_profile.assert_not_called()
