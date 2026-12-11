"""Unit tests for stacks/federate_oidc.py: the Federate client secret is a reference, never a value.

issues/2026-12-08-federate-secret-in-ui-template/. No synth, no AWS. The synth-level check
that no template carries the secret is test_federate_template_reference.py.

Run:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_federate_oidc.py -q
"""
from __future__ import annotations

import os
import sys

import pytest

_DEPLOYMENT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir, os.pardir))
if _DEPLOYMENT not in sys.path:
    sys.path.insert(0, _DEPLOYMENT)

from aws_cdk import App, Stack  # noqa: E402

from stacks.federate_oidc import (  # noqa: E402
    DEFAULT_ISSUER,
    client_secret_reference,
    federate_oidc_settings,
)

CANARY = "CANARYfederateSECRETvalue0123456789"
VERSION = "3e36c15f-2852-4dca-b832-ab071d505537"
BASE = {
    "FEDERATE_CLIENT_ID": "cms-demo-cognito",
    "FEDERATE_OIDC_SECRET_ID": "cms-staging-federate-oidc",
    "FEDERATE_OIDC_SECRET_VERSION_ID": VERSION,
}


def _render(settings) -> str:
    return Stack(App(), "S").resolve(client_secret_reference(settings))


class TestWhenFederateIsManaged:
    def test_needs_both_client_id_and_secret_id(self):
        assert federate_oidc_settings(BASE) is not None
        assert federate_oidc_settings({**BASE, "FEDERATE_CLIENT_ID": ""}) is None
        assert federate_oidc_settings({**BASE, "FEDERATE_OIDC_SECRET_ID": " "}) is None
        assert federate_oidc_settings({}) is None

    def test_client_id_and_issuer_pass_through(self):
        s = federate_oidc_settings({**BASE, "FEDERATE_ISSUER": "https://idp.federate.amazon.com"})
        assert (s.client_id, s.issuer) == ("cms-demo-cognito", "https://idp.federate.amazon.com")
        assert federate_oidc_settings(BASE).issuer == DEFAULT_ISSUER
        assert federate_oidc_settings({**BASE, "FEDERATE_ISSUER": ""}).issuer == DEFAULT_ISSUER


class TestReference:
    def test_pinned_reference_is_exact(self):
        """The exact string CloudFormation resolves; the version id is what makes a rotation
        change the template, so it must be in the string."""
        assert _render(federate_oidc_settings(BASE)) == (
            "{{resolve:secretsmanager:cms-staging-federate-oidc:SecretString:client_secret::"
            + VERSION + "}}"
        )

    def test_unpinned_reference_without_version(self, capsys):
        s = federate_oidc_settings({**BASE, "FEDERATE_OIDC_SECRET_VERSION_ID": ""})
        assert s.secret_version_id is None
        assert _render(s) == (
            "{{resolve:secretsmanager:cms-staging-federate-oidc:SecretString:client_secret::}}"
        )
        assert "not pinned" in capsys.readouterr().err


class TestLiteralSecret:
    def test_literal_without_secret_id_is_refused(self):
        with pytest.raises(ValueError) as exc:
            federate_oidc_settings(
                {"FEDERATE_CLIENT_ID": "cms-demo-cognito", "FEDERATE_CLIENT_SECRET": CANARY}
            )
        msg = str(exc.value)
        assert "FEDERATE_OIDC_SECRET_ID" in msg
        assert CANARY not in msg

    def test_literal_beside_secret_id_is_ignored(self, capsys):
        """A stale FEDERATE_CLIENT_SECRET in the shell must not reach anything the stack writes."""
        s = federate_oidc_settings({**BASE, "FEDERATE_CLIENT_SECRET": CANARY})
        assert CANARY not in repr(s)
        assert CANARY not in _render(s)
        err = capsys.readouterr().err
        assert "ignored" in err and CANARY not in err


class TestValidation:
    @pytest.mark.parametrize("bad", ["has space", "a}}b", "x:SecretString:y", "{{resolve:x}}"])
    def test_bad_secret_id(self, bad):
        with pytest.raises(ValueError, match="FEDERATE_OIDC_SECRET_ID"):
            federate_oidc_settings({**BASE, "FEDERATE_OIDC_SECRET_ID": bad})

    def test_secret_arn_is_accepted(self):
        arn = "arn:aws:secretsmanager:us-west-2:111111111111:secret:cms-staging-federate-oidc-AbCdEf"
        assert federate_oidc_settings({**BASE, "FEDERATE_OIDC_SECRET_ID": arn}).secret_id == arn

    @pytest.mark.parametrize("bad", ["short", "x" * 65, VERSION + "::", "AWSCURRENT"])
    def test_bad_version_id(self, bad):
        with pytest.raises(ValueError, match="FEDERATE_OIDC_SECRET_VERSION_ID"):
            federate_oidc_settings({**BASE, "FEDERATE_OIDC_SECRET_VERSION_ID": bad})
