"""preflight_region_clean.check_legacy_iam_role never deletes the account-global role and never blocks
(issue 2026-12-16-preflight-deletes-account-global-bedrock-role, prompt 382 item 4).

The role cms-<stage>-bedrock-agent-role is account-global; --auto-clean from any Region used to delete it. Now it is
reported only. A fake IAM client records every call; any mutating call fails the test.

MUTANTS (each caught here): the old delete block put back under --auto-clean; a detach-only variant; the check
returning 1 (blocker) when the role exists; the lookup-error path returning 1.

Run: cd deployment/scripts && ../.venv/bin/python -m pytest test_preflight_legacy_role.py -q
"""
from __future__ import annotations

import os
import sys
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import preflight_region_clean as pre  # noqa: E402

_READS = {"get_role", "list_attached_role_policies", "list_role_policies"}


class FakeIam:
    def __init__(self, exists: bool = True, error: str | None = None) -> None:
        self.exists, self.error, self.calls = exists, error, []

    def __getattr__(self, name):
        def call(**kwargs):
            self.calls.append(name)
            if name not in _READS:
                raise AssertionError(f"preflight made a mutating IAM call: {name}({kwargs})")
            if name == "get_role":
                if self.error:
                    raise ClientError({"Error": {"Code": self.error, "Message": "x"}}, "GetRole")
                if not self.exists:
                    raise ClientError({"Error": {"Code": "NoSuchEntity", "Message": "x"}}, "GetRole")
                return {"Role": {"RoleName": kwargs["RoleName"]}}
            if name == "list_attached_role_policies":
                return {"AttachedPolicies": [{"PolicyArn": "arn:aws:iam::aws:policy/X"}]}
            return {"PolicyNames": ["inline"]}
        return call


@pytest.mark.parametrize("auto_clean", [False, True])
def test_existing_role_is_reported_not_deleted_and_not_a_blocker(auto_clean, capsys):
    iam = FakeIam(exists=True)
    with patch("preflight_region_clean.boto3.client", return_value=iam):
        assert pre.check_legacy_iam_role("staging", auto_clean) == 0
    assert set(iam.calls) <= _READS
    assert "cms-staging-bedrock-agent-role" in capsys.readouterr().out


def test_missing_role_is_clean():
    iam = FakeIam(exists=False)
    with patch("preflight_region_clean.boto3.client", return_value=iam):
        assert pre.check_legacy_iam_role("test", True) == 0


def test_lookup_error_is_not_a_blocker_and_deletes_nothing():
    iam = FakeIam(error="AccessDenied")
    with patch("preflight_region_clean.boto3.client", return_value=iam):
        assert pre.check_legacy_iam_role("test", True) == 0
    assert iam.calls == ["get_role"]
