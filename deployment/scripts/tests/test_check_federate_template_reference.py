"""Unit tests for scripts/check_federate_template_reference.py (decision logic only, no AWS).

Run:
  cd deployment && .venv/bin/python -m pytest scripts/tests/test_check_federate_template_reference.py -q
"""
from __future__ import annotations

import os
import sys

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import check_federate_template_reference as chk  # noqa: E402

SID = "cms-staging-federate-oidc"
VID = "3e36c15f-2852-4dca-b832-ab071d505537"
VALUE = "CANARYfederateSECRETvalue0123456789"
REF = f"{{{{resolve:secretsmanager:{SID}:SecretString:client_secret::{VID}}}}}"


def _template(client_secret, n_idps=1):
    res = {
        f"Idp{i}": {
            "Type": "AWS::Cognito::UserPoolIdentityProvider",
            "Properties": {"ProviderDetails": {"client_id": "c", "client_secret": client_secret}},
        }
        for i in range(n_idps)
    }
    res["Other"] = {"Type": "AWS::S3::Bucket", "Properties": {}}
    return {"Resources": res}


def test_pinned_reference_passes():
    assert chk.idp_findings(_template(REF), SID, VID) == []


def test_literal_fails_without_echoing_it():
    findings = chk.idp_findings(_template(VALUE), SID, VID)
    assert findings and "literal" in findings[0]
    assert VALUE not in " ".join(findings)


def test_reference_to_an_old_version_fails():
    """After a rotation the deployed reference must name the new AWSCURRENT version."""
    stale = REF.replace(VID, "00000000-0000-4000-8000-000000000001")
    assert chk.idp_findings(_template(stale), SID, VID)


def test_unpinned_reference_fails():
    assert chk.idp_findings(_template(REF.replace(VID, "")), SID, VID)


def test_missing_or_extra_idp_fails():
    assert chk.idp_findings(_template(REF, n_idps=0), SID, VID)
    assert chk.idp_findings(_template(REF, n_idps=2), SID, VID)


def test_text_holds_value_finds_it_anywhere():
    assert chk.text_holds_value(f'{{"a": "x{VALUE}"}}', VALUE)
    assert chk.text_holds_value(f"client_secret: {VALUE}\n", VALUE)
    assert not chk.text_holds_value(REF, VALUE)


# ── main(): exit codes against a fake boto3 (0 PASS, 1 FAIL, 2 could not check) ──────────────
import json  # noqa: E402
import types  # noqa: E402

import pytest  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402


def _err(code, op):
    return ClientError({"Error": {"Code": code, "Message": code}}, op)


def _fake_boto3(*, secret=None, template=None, stack_missing=False, provider_secret=VALUE,
                provider_missing=False, provider_denied=False, pools=("us-west-2_x",),
                list_denied=False):
    secret = secret if secret is not None else {"client_id": "c", "client_secret": VALUE}

    class SM:
        def get_secret_value(self, SecretId):
            return {"VersionId": VID, "SecretString": json.dumps(secret)}

    class CFN:
        def get_template(self, StackName, TemplateStage):
            if stack_missing:
                raise _err("ValidationError", "GetTemplate")
            return {"TemplateBody": json.dumps(template)}

        def get_paginator(self, name):
            if list_denied:
                raise _err("AccessDenied", "ListStackResources")
            pages = [{"StackResourceSummaries": [
                {"ResourceType": "AWS::Cognito::UserPool", "PhysicalResourceId": p} for p in pools]}]
            return types.SimpleNamespace(paginate=lambda StackName: iter(pages))

    class IDP:
        def describe_identity_provider(self, UserPoolId, ProviderName):
            if provider_denied:
                raise _err("AccessDeniedException", "DescribeIdentityProvider")
            if provider_missing:
                raise _err("ResourceNotFoundException", "DescribeIdentityProvider")
            return {"IdentityProvider": {"ProviderDetails": {"client_secret": provider_secret}}}

    clients = {"secretsmanager": SM(), "cloudformation": CFN(), "cognito-idp": IDP()}
    return types.SimpleNamespace(client=lambda name, region_name=None: clients[name])


def _main(monkeypatch, capsys, fake, *extra):
    monkeypatch.setitem(sys.modules, "boto3", fake)
    rc = chk.main(["--stage", "staging", "--secret-id", SID, *extra])
    out = capsys.readouterr()
    assert VALUE not in out.out + out.err, "the check printed the secret"
    return rc, out.out + out.err


def test_main_passes_on_a_pinned_reference_and_matching_cognito(monkeypatch, capsys):
    rc, out = _main(monkeypatch, capsys, _fake_boto3(template=_template(REF)), "--check-cognito")
    assert rc == 0 and "PASS" in out


def test_main_fails_on_a_literal(monkeypatch, capsys):
    rc, out = _main(monkeypatch, capsys, _fake_boto3(template=_template(VALUE)))
    assert rc == 1 and "holds the secret" in out and "literal" in out


def test_main_fails_when_cognito_has_no_federate_provider(monkeypatch, capsys):
    """The 2026-08-11 outage state is a FAIL with its findings, not "could not check"."""
    fake = _fake_boto3(template=_template(REF, n_idps=0), provider_missing=True)
    rc, out = _main(monkeypatch, capsys, fake, "--check-cognito")
    assert rc == 1
    assert "found 0" in out and "no AmazonFederate provider" in out


def test_main_fails_when_cognito_holds_another_secret(monkeypatch, capsys):
    fake = _fake_boto3(template=_template(REF), provider_secret="someOTHERsecretVALUE0000000000")
    rc, out = _main(monkeypatch, capsys, fake, "--check-cognito")
    assert rc == 1 and "different secret" in out


@pytest.mark.parametrize("fake_kwargs", [
    {"stack_missing": True, "template": None},
    {"secret": {"client_id": "c"}, "template": None},
    {"secret": {"client_id": "c", "client_secret": ""}, "template": None},
], ids=["stack-missing", "secret-without-client_secret", "empty-client_secret"])
def test_main_could_not_check(monkeypatch, capsys, fake_kwargs):
    rc, out = _main(monkeypatch, capsys, _fake_boto3(**fake_kwargs))
    assert rc == 2 and "CANNOT CHECK" in out


def test_main_keeps_findings_when_a_later_call_errors(monkeypatch, capsys):
    """An unexpected error after a finding still FAILs (1) and prints the finding."""
    fake = _fake_boto3(template=_template(VALUE), provider_denied=True)
    rc, out = _main(monkeypatch, capsys, fake, "--check-cognito")
    assert rc == 1 and "literal" in out and "AccessDeniedException" in out


def test_main_never_passes_when_cognito_could_not_be_read(monkeypatch, capsys):
    """Fail-closed: an unknown error with nothing found yet is 2, never PASS."""
    fake = _fake_boto3(template=_template(REF), provider_denied=True)
    rc, out = _main(monkeypatch, capsys, fake, "--check-cognito")
    assert rc == 2 and "PASS" not in out


def test_main_keeps_findings_when_the_stack_listing_fails(monkeypatch, capsys):
    fake = _fake_boto3(template=_template(VALUE), list_denied=True)
    rc, out = _main(monkeypatch, capsys, fake, "--check-cognito")
    assert rc == 1 and "literal" in out and "CANNOT CHECK" in out


def test_main_fails_when_the_stack_has_no_user_pool(monkeypatch, capsys):
    rc, out = _main(monkeypatch, capsys, _fake_boto3(template=_template(REF), pools=()), "--check-cognito")
    assert rc == 1 and "found 0" in out


def test_main_could_not_check_a_missing_synth_output(monkeypatch, capsys, tmp_path):
    rc, out = _main(monkeypatch, capsys, _fake_boto3(template=None), "--synth-dir", str(tmp_path))
    assert rc == 2 and "not found" in out


def test_main_finds_the_secret_in_any_synth_output_file(monkeypatch, capsys, tmp_path):
    (tmp_path / "cms-staging-ui.template.json").write_text(json.dumps(_template(REF)))
    (tmp_path / "tree.json").write_text(json.dumps({"props": {"client_secret": VALUE}}))
    rc, out = _main(monkeypatch, capsys, _fake_boto3(template=None), "--synth-dir", str(tmp_path))
    assert rc == 1 and "tree.json holds the secret" in out


def test_main_empty_secret_never_passes_even_when_cognito_is_empty_too(monkeypatch, capsys):
    fake = _fake_boto3(secret={"client_id": "c", "client_secret": ""}, template=_template(REF),
                       provider_secret="")
    rc, out = _main(monkeypatch, capsys, fake, "--check-cognito")
    assert rc == 2 and "PASS" not in out
