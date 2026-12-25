# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""`verify_served_runtime_config.py` fails a deploy whose served runtimeConfig.json is incomplete.

Issue issues/2026-10-22-served-runtime-config-guard/ (prevention item 1 of
issues/2026-10-17-ui-deploy-skipped-runtime-config-refresh/). The expected keys come from
`build_runtime_config.py`, the module the `regenerate-runtime-config` recipe runs, so the
parity tests below run the REAL recipe (`make -n` + `sh`, fake `aws` first on PATH) and
check the verifier against what it uploads.

AWS clients are real botocore clients behind a Stubber, with dummy credentials and a dead
endpoint, so an unstubbed call fails instead of reaching AWS.
"""

import copy
import io
import json
import os
import pathlib
import stat
import subprocess
import sys
import urllib.error

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

DEPLOYMENT_DIR = pathlib.Path(__file__).resolve().parents[2]
MAKEFILE = DEPLOYMENT_DIR / "Makefile"
sys.path.insert(0, str(DEPLOYMENT_DIR / "scripts"))

import build_runtime_config as brc  # noqa: E402
import readonly_guard  # noqa: E402
import verify_served_runtime_config as vsrc  # noqa: E402

STAGE = "vsrctest"
SITE = "https://site.example.test"
DIST = "EDISTEXAMPLE"
WIRED_TARGETS = ["phase1", "ui-quick-deploy", "data-processing", "deploy-simulation",
                 "deploy-commands", "deploy-ws-fanout", "phase-finish"]
VERIFY_CALL = ("@$(MAKE) verify-served-runtime-config AWS_PROFILE=$(AWS_PROFILE) "
               "AWS_REGION=$(AWS_REGION) DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE)")
# These two just deployed cms-<stage>-ui, so a missing one is an error there.
REQUIRES_UI_STACK = {"phase1", "ui-quick-deploy"}

INPUTS = {
    "REGION": "us-west-2", "UI_POOL": "<user-pool-id>", "UI_CLIENT": "<client-id>",
    "UI_IDPOOL": "<identity-pool-id>", "UI_API": "https://ui.example.test/staging/",
    "UI_WS": "wss://ws.example.test/staging", "UI_MAP": "<map>", "UI_PLACE": "<place-index>",
    "UI_ROUTE": "<route-calculator>", "DP_API": "https://dp.example.test/staging/",
    "SIM_API": "https://sim.example.test/staging/", "CMD_API": "https://cmd.example.test/staging/",
    "VSA_API": "https://vsa.example.test/staging/", "COG_DOMAIN": "x.auth.example.test",
    "DMS_API": "https://dms.example.test/staging/", "DMS_UI_ORIGIN": "https://dmsui.example.test",
    "RESOLVED_AT": "2026-10-22T12:00:00Z", "UNRESOLVED": "",
}
# Named literally, not read from build_runtime_config, so a change to OPTIONAL_INPUTS
# changes what the code under test does without also changing what the tests expect.
STACK_INPUTS = {
    "DP_API": f"cms-{STAGE}-data-processing",
    "SIM_API": f"cms-{STAGE}-simulation",
    "CMD_API": f"cms-{STAGE}-commands",
    "VSA_API": f"vsa-{STAGE}-api",
}
ALL_OPTIONAL = set(STACK_INPUTS) | {"DMS_API", "DMS_UI_ORIGIN"}

# What the cms-<stage>-ui stack's BucketDeployment writes (ui_stack.py's runtime config):
# the copy the site served from 2026-10-13 to 2026-10-17.
CDK_COPY = {
    "awsRegion": "us-west-2",
    "mapAuth": {"identityPoolClient": "cognito-idp.us-west-2.amazonaws.com/<user-pool-id>",
                "mapName": "<map>", "identityPoolId": "<identity-pool-id>"},
    "locationServices": {"mapName": "<map>", "placeIndexName": "<place-index>",
                         "routeCalculatorName": "<route-calculator>", "region": "us-west-2",
                         "enabled": True},
    "isDemoMode": "false",
    "apiEndpoint": "https://ui.example.test/staging/",
    "wsEndpoint": "wss://ws.example.test/staging",
    "userPreferencesApiEndpoint": "https://ui.example.test/staging/",
    "awsCredentials": {"region": "us-west-2", "identityPoolId": "<identity-pool-id>",
                       "userPoolId": "<user-pool-id>", "userPoolWebClientId": "<client-id>"},
    "dataProcessingApiEndpoint": "https://dp.example.test/staging/",
    "simulationApiEndpoint": "https://sim.example.test/staging/",
    "commandsApiEndpoint": "https://cmd.example.test/staging/",
    "cognitoDomain": "x.auth.example.test",
    "bedrockAgent": {"agentId": "", "agentAliasId": "", "region": "us-west-2", "agents": {}},
    "_resolved_at": "2026-10-13T20:55:34Z",
    "_unresolved_endpoints": [],
}


@pytest.fixture(autouse=True)
def _no_real_aws(monkeypatch):
    for key in list(os.environ):
        if key.startswith("AWS_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("AWS_CONFIG_FILE", os.devnull)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", os.devnull)
    for key in ("DMS_API_ENDPOINT", "DMS_UI_CALLBACK_ORIGIN", "COGNITO_DOMAIN"):
        monkeypatch.delenv(key, raising=False)
    before = boto3.DEFAULT_SESSION
    yield
    readonly_guard._uninstall_process_guard_for_tests()
    if boto3.DEFAULT_SESSION is not None:
        boto3.DEFAULT_SESSION.events.unregister("before-call.*.*", unique_id="readonly-guard")
    boto3.DEFAULT_SESSION = before


def _config(tmp_path, **settings):
    cfg = tmp_path / "config"
    cfg.mkdir(exist_ok=True)
    (cfg / f"{STAGE}.env").write_text("".join(f"{k}={v}\n" for k, v in settings.items()))
    return cfg


def _doc(set_optional=ALL_OPTIONAL, **overrides):
    """The generator's document for realistic inputs, unset optional inputs blank."""
    inputs = dict(INPUTS)
    for name in ALL_OPTIONAL - set(set_optional):
        inputs[name] = ""
    inputs.update(overrides)
    return brc.build(inputs)


class FakeCloudFormation:
    """Answers by StackName, in any order, as CloudFormation does: a missing stack is a
    ValidationError "does not exist". ``error_for`` is (stack name, error code, message) for
    a stack whose read fails some other way."""

    def __init__(self, present, ui_outputs, error_for=None, ui_exists=True):
        self.present, self.ui_outputs, self.error_for = set(present), ui_outputs, error_for
        self.ui_exists = ui_exists
        self.calls = []

    def describe_stacks(self, **kwargs):
        assert set(kwargs) == {"StackName"}, kwargs
        name = kwargs["StackName"]
        self.calls.append(name)
        if self.error_for and name == self.error_for[0]:
            _, code, message = self.error_for
            raise ClientError({"Error": {"Code": code, "Message": message}}, "DescribeStacks")
        if name == f"cms-{STAGE}-ui" and self.ui_exists:
            return {"Stacks": [_stack(name, self.ui_outputs)]}
        if name in self.present:
            return {"Stacks": [_stack(name)]}
        raise ClientError({"Error": {"Code": "ValidationError",
                                     "Message": f"Stack with id {name} does not exist"}}, "DescribeStacks")

    def get_paginator(self, operation):
        assert operation == "list_stack_resources", operation
        ui = f"cms-{STAGE}-ui"

        class Paginator:
            def paginate(self, **kwargs):
                assert kwargs == {"StackName": ui}, kwargs
                yield {"StackResourceSummaries": [
                    _resource("FrontendBucket", "AWS::S3::Bucket", "<bucket>")]}
                yield {"StackResourceSummaries": [
                    _resource("FrontendDistribution", "AWS::CloudFront::Distribution", DIST)]}

        return Paginator()


class World:
    """Fake CloudFormation, and stubbed CloudFront with one queued response per poll."""

    def __init__(self, present=None, invalidations=(("Completed",),), dp_error=None,
                 outputs=None, ui_exists=True, cloudfront_error=None, ui_error=None):
        """``dp_error`` / ``ui_error``: (code, message) the data-processing / ui stack read
        fails with."""
        present_stacks = set(STACK_INPUTS.values()) if present is None else \
            {STACK_INPUTS[name] for name in present}
        outputs = {"CustomDomainURL": SITE, "CloudFrontURL": "https://dexample.cloudfront.net"} \
            if outputs is None else outputs
        self.cfn = FakeCloudFormation(present_stacks, outputs,
                                      error_for=((f"cms-{STAGE}-ui", *ui_error) if ui_error else
                                                 (STACK_INPUTS["DP_API"], *dp_error) if dp_error
                                                 else None),
                                      ui_exists=ui_exists)
        self.cf = boto3.client("cloudfront", region_name="us-east-1")
        self.cf_stub = Stubber(self.cf)
        if cloudfront_error:
            self.cf_stub.add_client_error("list_invalidations", service_error_code=cloudfront_error,
                                          service_message="denied", http_status_code=403,
                                          expected_params={"DistributionId": DIST})
            invalidations = ()
        for poll in invalidations:
            self.cf_stub.add_response("list_invalidations", {"InvalidationList": {
                "Marker": "", "MaxItems": 100, "IsTruncated": False, "Quantity": len(poll),
                "Items": [{"Id": f"I{i}", "CreateTime": "2026-10-22T12:00:00Z", "Status": s}
                          for i, s in enumerate(poll)]}}, {"DistributionId": DIST})
        self.cf_stub.activate()
        self.clients = {"cloudformation": self.cfn, "cloudfront": self.cf}

    def cf_drained(self):
        try:
            self.cf_stub.assert_no_pending_responses()
            return True
        except AssertionError:
            return False


def _stack(name, outputs=None):
    s = {"StackName": name, "CreationTime": "2026-10-01T00:00:00Z", "StackStatus": "UPDATE_COMPLETE"}
    if outputs:
        s["Outputs"] = [{"OutputKey": k, "OutputValue": v} for k, v in outputs.items()]
    return s


def _resource(logical, kind, physical):
    return {"LogicalResourceId": logical, "ResourceType": kind, "PhysicalResourceId": physical,
            "LastUpdatedTimestamp": "2026-10-01T00:00:00Z", "ResourceStatus": "UPDATE_COMPLETE"}


class Clock:
    def __init__(self):
        self.t, self.sleeps = 0.0, []

    def __call__(self):
        return self.t

    def sleep(self, dt):
        self.sleeps.append(dt)
        self.t += dt


def _main(tmp_path, world, body, *, environ=None, extra=(), clock=None):
    clock = clock or Clock()
    fetched = []

    def fetch_url(url):
        fetched.append((url, world.cf_drained()))
        return body if isinstance(body, bytes) else json.dumps(body).encode()

    rc = vsrc.main(["--stage", STAGE, "--region", "us-west-2", "--config-dir",
                    str(tmp_path / "config"), *extra],
                   clients=world.clients, fetch_url=fetch_url, sleep=clock.sleep, clock=clock,
                   environ={} if environ is None else environ)
    return rc, fetched, clock


# ── The verdict on a served document ──────────────────────────────────────────

def test_the_generators_document_passes():
    assert vsrc.check(_doc(), brc.expected_shape(ALL_OPTIONAL)) == []


def test_a_served_copy_without_vsaApiEndpoint_fails():
    served = _doc()
    del served["vsaApiEndpoint"]
    assert vsrc.check(served, brc.expected_shape(ALL_OPTIONAL)) == ["missing vsaApiEndpoint"]


def test_the_cdk_copy_fails_on_bedrockAgent_and_the_missing_keys():
    problems = vsrc.check(CDK_COPY, brc.expected_shape(ALL_OPTIONAL))
    assert sorted(p for p in problems if p.startswith("missing ")) == [
        "missing dmsApiEndpoint", "missing dmsUiOrigin", "missing signInLabel", "missing vsaApiEndpoint"]
    assert [p for p in problems if p.startswith("bedrockAgent is present")], problems
    assert len(problems) == 5, problems


def test_bedrockAgent_alone_fails_a_complete_document():
    served = _doc()
    served["bedrockAgent"] = {"agentId": "", "agentAliasId": "", "region": "us-west-2", "agents": {}}
    problems = vsrc.check(served, brc.expected_shape(ALL_OPTIONAL))
    assert len(problems) == 1 and problems[0].startswith("bedrockAgent is present"), problems


def test_an_empty_expected_value_fails():
    shape = brc.expected_shape(ALL_OPTIONAL)
    assert vsrc.check(_doc(VSA_API=""), shape) == ["empty vsaApiEndpoint"]
    # Whitespace counts as empty. identityPoolClient still has its prefix, so only
    # the bare pool id is reported.
    assert vsrc.check(_doc(UI_POOL="  "), shape) == ["empty awsCredentials.userPoolId"]
    assert vsrc.check(_doc(VSA_API=7), shape) == ["empty vsaApiEndpoint"]


def test_an_empty_value_for_an_unset_input_passes():
    unset_vsa = ALL_OPTIONAL - {"VSA_API"}
    assert vsrc.check(_doc(unset_vsa), brc.expected_shape(unset_vsa)) == []


def test_a_missing_nested_key_is_named():
    served = _doc()
    del served["awsCredentials"]["userPoolWebClientId"]
    assert vsrc.check(served, brc.expected_shape(ALL_OPTIONAL)) == [
        "missing awsCredentials.userPoolWebClientId"]


@pytest.mark.parametrize("value", ["", None, "x", ["a"]])
def test_an_expected_object_served_as_something_else_fails(value):
    served = _doc()
    served["mapAuth"] = value
    assert vsrc.check(served, brc.expected_shape(ALL_OPTIONAL)) == ["mapAuth is not an object"]


def test_a_served_none_string_counts_as_empty():
    # What `aws ... --output text` prints for an output the stack lacks.
    assert vsrc.check(_doc(SIM_API="None"), brc.expected_shape(ALL_OPTIONAL)) == [
        "empty simulationApiEndpoint"]


@pytest.mark.parametrize("value", [["vsaApiEndpoint"], "vsaApiEndpoint", None])
def test_a_non_empty_unresolved_list_fails(value):
    served = _doc()
    served["_unresolved_endpoints"] = value
    problems = vsrc.check(served, brc.expected_shape(ALL_OPTIONAL))
    assert problems == [f"_unresolved_endpoints is {value!r}, expected []"]


# ── main(): inputs, the site, the wait, the fetch ─────────────────────────────

# phase1 and ui-quick-deploy pass --require-ui-stack; their ui stack always exists.
@pytest.mark.parametrize("extra", [(), ("--require-ui-stack",)])
def test_main_passes_the_generators_document(tmp_path, extra):
    _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test", DMS_API_ENDPOINT=INPUTS["DMS_API"],
            DMS_UI_CALLBACK_ORIGIN=INPUTS["DMS_UI_ORIGIN"])
    world = World()
    rc, fetched, _ = _main(tmp_path, world, _doc(), extra=extra)
    assert rc == 0
    assert fetched == [(f"{SITE}/runtimeConfig.json", True)]
    assert sorted(world.cfn.calls) == sorted([*STACK_INPUTS.values(), f"cms-{STAGE}-ui"])


@pytest.mark.parametrize("extra", [(), ("--require-ui-stack",)])
def test_main_fails_a_copy_without_vsaApiEndpoint(tmp_path, capsys, extra):
    _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test", DMS_API_ENDPOINT=INPUTS["DMS_API"],
            DMS_UI_CALLBACK_ORIGIN=INPUTS["DMS_UI_ORIGIN"])
    served = _doc()
    del served["vsaApiEndpoint"]
    rc, _, _ = _main(tmp_path, World(), served, extra=extra)
    assert rc == 1
    assert "missing vsaApiEndpoint" in capsys.readouterr().err


def test_main_fails_the_cdk_copy(tmp_path, capsys):
    _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test", DMS_API_ENDPOINT=INPUTS["DMS_API"],
            DMS_UI_CALLBACK_ORIGIN=INPUTS["DMS_UI_ORIGIN"])
    rc, _, _ = _main(tmp_path, World(), CDK_COPY)
    err = capsys.readouterr().err
    assert rc == 1
    assert "bedrockAgent is present" in err and "missing vsaApiEndpoint" in err


def test_unset_dms_ui_callback_origin_passes_without_dmsUiOrigin(tmp_path):
    _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test", DMS_API_ENDPOINT=INPUTS["DMS_API"])
    served = _doc(ALL_OPTIONAL - {"DMS_UI_ORIGIN"})
    assert "dmsUiOrigin" not in served
    rc, _, _ = _main(tmp_path, World(), served)
    assert rc == 0


def test_set_dms_ui_callback_origin_requires_dmsUiOrigin(tmp_path, capsys):
    # The control for the test above: the same served copy fails once the input is set.
    _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test", DMS_API_ENDPOINT=INPUTS["DMS_API"],
            DMS_UI_CALLBACK_ORIGIN=INPUTS["DMS_UI_ORIGIN"])
    rc, _, _ = _main(tmp_path, World(), _doc(ALL_OPTIONAL - {"DMS_UI_ORIGIN"}))
    assert rc == 1
    assert "missing dmsUiOrigin" in capsys.readouterr().err


def test_a_missing_vsa_stack_allows_an_empty_vsaApiEndpoint(tmp_path):
    _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test", DMS_API_ENDPOINT=INPUTS["DMS_API"],
            DMS_UI_CALLBACK_ORIGIN=INPUTS["DMS_UI_ORIGIN"])
    world = World(present={"DP_API", "SIM_API", "CMD_API"})
    rc, _, _ = _main(tmp_path, world, _doc(ALL_OPTIONAL - {"VSA_API"}))
    assert rc == 0


def test_an_existing_vsa_stack_requires_vsaApiEndpoint(tmp_path, capsys):
    _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test", DMS_API_ENDPOINT=INPUTS["DMS_API"],
            DMS_UI_CALLBACK_ORIGIN=INPUTS["DMS_UI_ORIGIN"])
    rc, _, _ = _main(tmp_path, World(), _doc(ALL_OPTIONAL - {"VSA_API"}))
    assert rc == 1
    assert "empty vsaApiEndpoint" in capsys.readouterr().err


def test_fetches_only_after_every_invalidation_completes(tmp_path):
    _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test", DMS_API_ENDPOINT=INPUTS["DMS_API"],
            DMS_UI_CALLBACK_ORIGIN=INPUTS["DMS_UI_ORIGIN"])
    world = World(invalidations=[("InProgress", "Completed"), ("InProgress", "Completed"),
                                 ("Completed", "Completed")])
    rc, fetched, clock = _main(tmp_path, world, _doc(), extra=("--interval", "7"))
    assert rc == 0
    assert fetched == [(f"{SITE}/runtimeConfig.json", True)], "fetched before the invalidation completed"
    assert clock.sleeps == [7.0, 7.0]


def test_an_invalidation_that_never_completes_is_unevaluated(tmp_path):
    _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test")
    world = World(invalidations=[("InProgress",)] * 4)
    rc, fetched, clock = _main(tmp_path, world, _doc(),
                               extra=("--timeout", "30", "--interval", "10"))
    assert rc == 2
    assert fetched == []
    assert clock.sleeps == [10.0, 10.0, 10.0]


def test_a_failed_stack_read_is_unevaluated(tmp_path):
    _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test")
    rc, fetched, _ = _main(tmp_path, World(dp_error=("AccessDenied", "denied")), _doc())
    assert rc == 2
    assert fetched == []


def test_a_missing_ui_stack_is_not_applicable(tmp_path, capsys):
    # A wired target may run before `make phase1` (nothing is served yet); data-processing refuses earlier since R23.
    _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test")
    world = World(ui_exists=False, invalidations=())
    rc, fetched, _ = _main(tmp_path, world, _doc())
    assert rc == 0
    assert fetched == []
    assert f"stack cms-{STAGE}-ui does not exist yet" in capsys.readouterr().out
    assert world.cfn.calls == [f"cms-{STAGE}-ui"]


@pytest.mark.parametrize("error", [
    ("AccessDenied", "User is not authorized to perform: cloudformation:DescribeStacks"),
    # Also a ValidationError, but not "does not exist": a malformed stack name.
    ("ValidationError", "1 validation error detected: Value 'cms-x_y-ui' at 'stackName' "
                        "failed to satisfy constraint"),
])
def test_a_ui_stack_that_cannot_be_read_is_unevaluated_not_missing(tmp_path, capsys, error):
    # A missing ui stack passes as not applicable, so no other read failure may be taken
    # for a missing one.
    _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test")
    rc, fetched, _ = _main(tmp_path, World(ui_error=error, invalidations=()), _doc())
    out = capsys.readouterr()
    assert rc == 2
    assert fetched == []
    assert "Not applicable" not in out.out and f"describe-stacks cms-{STAGE}-ui failed" in out.err


def test_a_missing_ui_stack_is_an_error_when_required(tmp_path, capsys):
    _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test")
    rc, fetched, _ = _main(tmp_path, World(ui_exists=False, invalidations=()), _doc(),
                           extra=("--require-ui-stack",))
    out = capsys.readouterr()
    assert rc == 2
    assert fetched == []
    assert "Not applicable" not in out.out and "though this target just deployed it" in out.err


def test_a_cognito_domain_from_the_environment_alone_enables_the_check(tmp_path, capsys):
    # The path the recipe's own refusal message recommends: COGNITO_DOMAIN on the make
    # command line, no config file for the stage.
    rc, fetched, _ = _main(tmp_path, World(), CDK_COPY,
                           environ={"COGNITO_DOMAIN": "x.auth.example.test"})
    assert rc == 1
    assert len(fetched) == 1
    assert "bedrockAgent is present" in capsys.readouterr().err


def test_a_cloudfront_error_is_unevaluated(tmp_path):
    _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test")
    rc, fetched, _ = _main(tmp_path, World(cloudfront_error="AccessDenied"), _doc())
    assert rc == 2
    assert fetched == []


def test_a_body_that_is_not_json_fails(tmp_path, capsys):
    _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test", DMS_API_ENDPOINT=INPUTS["DMS_API"],
            DMS_UI_CALLBACK_ORIGIN=INPUTS["DMS_UI_ORIGIN"])
    rc, _, _ = _main(tmp_path, World(), b"<!doctype html><html></html>")
    assert rc == 1
    assert "not JSON" in capsys.readouterr().err


def test_the_cloudfront_url_is_used_without_a_custom_domain(tmp_path):
    _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test", DMS_API_ENDPOINT=INPUTS["DMS_API"],
            DMS_UI_CALLBACK_ORIGIN=INPUTS["DMS_UI_ORIGIN"])
    world = World(outputs={"CloudFrontURL": "https://dexample.cloudfront.net"})
    rc, fetched, _ = _main(tmp_path, world, _doc())
    assert rc == 0
    assert fetched[0][0] == "https://dexample.cloudfront.net/runtimeConfig.json"


def test_no_cognito_domain_means_not_applicable_and_no_aws_calls(tmp_path, capsys):
    _config(tmp_path, DMS_API_ENDPOINT=INPUTS["DMS_API"])

    class Untouchable:
        def __getattr__(self, name):
            raise AssertionError(f"AWS client used: {name}")

    rc = vsrc.main(["--stage", STAGE, "--config-dir", str(tmp_path / "config")],
                   clients={"cloudformation": Untouchable(), "cloudfront": Untouchable()},
                   fetch_url=lambda url: pytest.fail("fetched"), environ={})
    assert rc == 0
    assert "Not applicable" in capsys.readouterr().out


def test_main_installs_the_readonly_guard(tmp_path):
    _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test", DMS_API_ENDPOINT=INPUTS["DMS_API"],
            DMS_UI_CALLBACK_ORIGIN=INPUTS["DMS_UI_ORIGIN"])
    assert not readonly_guard.process_guard_installed()
    _main(tmp_path, World(), _doc())
    assert readonly_guard.process_guard_installed()


# ── Resolving optional settings the recipe's way ──────────────────────────────

def test_the_environment_wins_over_the_config_file(tmp_path):
    cfg = _config(tmp_path, DMS_UI_CALLBACK_ORIGIN="https://file.example.test")
    assert vsrc.read_setting("DMS_UI_CALLBACK_ORIGIN", STAGE, {"DMS_UI_CALLBACK_ORIGIN": "https://env.test"},
                             cfg) == "https://env.test"
    assert vsrc.read_setting("DMS_UI_CALLBACK_ORIGIN", STAGE, {}, cfg) == "https://file.example.test"


def test_the_first_config_line_counts_even_when_empty(tmp_path):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / f"{STAGE}.env").write_text("DMS_API_ENDPOINT=\nDMS_API_ENDPOINT=https://later.test/\n")
    assert not vsrc.setting_is_set("DMS_API_ENDPOINT", STAGE, {}, cfg)


def test_an_origin_of_only_a_slash_is_unset(tmp_path):
    cfg = _config(tmp_path, DMS_UI_CALLBACK_ORIGIN="/")
    assert not vsrc.setting_is_set("DMS_UI_CALLBACK_ORIGIN", STAGE, {}, cfg)


def test_no_config_file_means_unset(tmp_path):
    assert not vsrc.setting_is_set("DMS_API_ENDPOINT", STAGE, {}, tmp_path / "nowhere")
    assert vsrc.cognito_domain(STAGE, {}, tmp_path / "nowhere") == ""


def test_a_blank_cognito_environment_value_falls_back_to_the_file(tmp_path):
    cfg = _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test")
    assert vsrc.cognito_domain(STAGE, {"COGNITO_DOMAIN": "  "}, cfg) == "x.auth.example.test"


# ── fetch(): past the cache, https only ───────────────────────────────────────

def test_fetch_sends_cache_control_no_cache(monkeypatch):
    seen = []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def urlopen(request, timeout):
        seen.append((request, timeout))
        return Resp(b"{}")

    monkeypatch.setattr(vsrc.urllib.request, "urlopen", urlopen)
    assert vsrc.fetch(f"{SITE}/runtimeConfig.json") == b"{}"
    (request, timeout), = seen
    assert request.get_header("Cache-control") == "no-cache"
    assert request.get_method() == "GET" and request.full_url == f"{SITE}/runtimeConfig.json"
    assert timeout == vsrc.FETCH_TIMEOUT_S


def test_an_http_error_is_unevaluated(monkeypatch):
    def urlopen(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)

    monkeypatch.setattr(vsrc.urllib.request, "urlopen", urlopen)
    with pytest.raises(vsrc.CannotEvaluate, match="HTTP 403"):
        vsrc.fetch(f"{SITE}/runtimeConfig.json")


@pytest.mark.parametrize("base", ["http://site.example.test", "file:///etc/passwd", "site.example.test"])
def test_only_https_is_fetched(base):
    with pytest.raises(vsrc.CannotEvaluate, match="not an https URL"):
        vsrc.runtime_config_url(base)


def test_the_path_comes_from_the_check_not_the_base():
    assert vsrc.runtime_config_url("https://site.example.test/some/path") == \
        "https://site.example.test/runtimeConfig.json"


# ── The generator module ──────────────────────────────────────────────────────

def test_the_generator_refuses_a_missing_input(capsys):
    env = dict(INPUTS)
    del env["VSA_API"]
    assert brc.main(env) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "VSA_API" in captured.err


def test_the_optional_inputs_are_the_four_sibling_stacks_two_dms_settings_and_the_sign_in_provider():
    assert brc.OPTIONAL_INPUTS == {
        **{name: ("stack", stack.replace(STAGE, "{stage}")) for name, stack in STACK_INPUTS.items()},
        "DMS_API": ("setting", "DMS_API_ENDPOINT"),
        "DMS_UI_ORIGIN": ("setting", "DMS_UI_CALLBACK_ORIGIN"),
        "UI_IDP": ("sign_in", "CMS_UI_IDENTITY_PROVIDER"),
    }


def test_expected_shape_refuses_an_unknown_optional_input():
    with pytest.raises(ValueError):
        brc.expected_shape({"NOT_AN_INPUT"})


# ── Parity with the real recipe ───────────────────────────────────────────────

FAKE_AWS = r"""#!/bin/sh
# Stacks this fake knows: the ui stack and FAKE_KNOWN. Any other name, or one in
# FAKE_MISSING, does not exist, so a recipe asking for a renamed stack gets nothing.
case "$*" in
  *"describe-stacks"*|*"list-stack-resources"*)
    known=0
    for s in $FAKE_KNOWN; do case "$*" in *"--stack-name $s "*) known=1 ;; esac; done
    [ "$known" = 1 ] || exit 255
    for s in $FAKE_MISSING; do case "$*" in *"--stack-name $s "*) exit 255 ;; esac; done ;;
esac
case "$*" in
  *"describe-stacks"*"StackStatus"*) echo CREATE_COMPLETE ;;
  *"describe-stacks"*)
    key=$(printf '%s' "$*" | sed -n "s/.*OutputKey==[\`']\([A-Za-z]*\)[\`'].*/\1/p")
    # The CLI's answer for an output the stack doesn't have.
    if [ "$key" = "$FAKE_NONE_OUTPUT" ]; then echo None; else printf 'https://stub-%s.example.test/' "$key"; fi ;;
  *"list-stack-resources"*"S3::Bucket"*) echo stub-bucket ;;
  *"list-stack-resources"*"CloudFront"*) echo STUBDIST ;;
  *"location list-maps"*) echo None ;;
  *"s3 cp"*) cp "$3" "$FAKE_UPLOAD" ;;
  *"create-invalidation"*) echo INV123 ;;
esac
exit 0
"""


def _recipe_upload(tmp_path, missing=(), none_output=""):
    """Run `regenerate-runtime-config` for STAGE (config in tmp_path) with a fake aws."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    fake = bindir / "aws"
    fake.write_text(FAKE_AWS)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    upload = tmp_path / "uploaded.json"
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")
           and k not in ("DMS_API_ENDPOINT", "DMS_UI_CALLBACK_ORIGIN", "COGNITO_DOMAIN")}
    env.update(PATH=f"{bindir}:{os.environ['PATH']}", FAKE_UPLOAD=str(upload), AWS_REGION="us-west-2",
               AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
               AWS_EC2_METADATA_DISABLED="true", FAKE_MISSING=" ".join(missing),
               FAKE_KNOWN=" ".join([f"cms-{STAGE}-ui", *STACK_INPUTS.values()]),
               FAKE_NONE_OUTPUT=none_output)
    recipe = subprocess.run(["make", "-n", "-f", str(MAKEFILE), "regenerate-runtime-config",
                             f"DEPLOYMENT_STAGE={STAGE}"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, check=True).stdout
    proc = subprocess.run(["sh", "-c", recipe], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return json.loads(upload.read_text()), recipe


def _leaf_paths(obj, prefix=()):
    for key, value in obj.items():
        if isinstance(value, dict):
            yield from _leaf_paths(value, prefix + (key,))
        yield prefix + (key,)


PARITY = {
    "every-input-set": (dict(DMS_API_ENDPOINT=INPUTS["DMS_API"],
                             DMS_UI_CALLBACK_ORIGIN=INPUTS["DMS_UI_ORIGIN"]), ()),
    "no-dms-settings": ({}, ()),
    "no-vsa-or-simulation-stack": (dict(DMS_UI_CALLBACK_ORIGIN=INPUTS["DMS_UI_ORIGIN"]),
                                   ("SIM_API", "VSA_API")),
}


@pytest.mark.parametrize("case", sorted(PARITY))
def test_the_recipes_upload_passes_and_every_dropped_key_fails(tmp_path, case):
    settings, missing = PARITY[case]
    _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test", **settings)
    upload, _ = _recipe_upload(tmp_path, missing=[STACK_INPUTS[m] for m in missing])
    present = set(STACK_INPUTS) - set(missing)
    rc, _, _ = _main(tmp_path, World(present=present), upload)
    assert rc == 0, f"the verifier rejects what the generator uploads ({case})"
    for path in _leaf_paths(upload):
        served = copy.deepcopy(upload)
        node = served
        for key in path[:-1]:
            node = node[key]
        del node[path[-1]]
        rc, _, _ = _main(tmp_path, World(present=present), served)
        assert rc == 1, f"dropping {'.'.join(path)} from the upload passed ({case})"


@pytest.mark.parametrize("output,key", [
    ("SimulationApiUrl", "simulationApiEndpoint"),   # read by the recipe's get_out
    ("RestApiUrl", "vsaApiEndpoint"),                # read on the recipe's own VSA_API line
])
def test_a_present_stack_without_its_output_is_unresolved_not_none(tmp_path, output, key):
    # aws --output text prints "None" for an output the stack lacks (a first create left
    # in ROLLBACK_COMPLETE has no Outputs). The recipe must list it, not write "None".
    _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test")
    upload, _ = _recipe_upload(tmp_path, none_output=output)
    assert upload[key] == ""
    assert upload["_unresolved_endpoints"] == [key]
    rc, _, _ = _main(tmp_path, World(), upload)
    assert rc == 1


def test_a_stack_the_recipe_cannot_read_fails_the_check(tmp_path):
    # The fake aws answers only for the ui stack and the OPTIONAL_INPUTS stacks, so a
    # recipe that asks for a renamed stack gets nothing back, as it does here for one it
    # is told is missing; with that stack present, the check must fail the upload.
    # (Battery mutant "recipe-stack-renamed" renames it in the recipe itself.)
    _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test")
    upload, _ = _recipe_upload(tmp_path, missing=[STACK_INPUTS["SIM_API"]])
    rc, _, _ = _main(tmp_path, World(), upload)
    assert rc == 1


def test_the_recipe_passes_every_input_through_the_environment(tmp_path):
    _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test")
    _, recipe = _recipe_upload(tmp_path)
    assert "python3 -c" not in recipe, "generator source is back in the recipe"
    call_start = recipe.index('REGION="$REGION"')
    call = recipe[call_start:recipe.index("scripts/build_runtime_config.py", call_start)]
    for name in brc.INPUTS:
        assert f'{name}="${name}"' in call, f"the recipe does not pass {name}"


# ── Makefile wiring ───────────────────────────────────────────────────────────

def _recipes():
    """{target: [recipe lines]} for every rule in the Makefile."""
    recipes, current = {}, None
    for line in MAKEFILE.read_text().splitlines():
        if line.startswith("\t"):
            if current is not None:
                recipes[current][1].append(line[1:])
            continue
        if line.strip() == "" or line.startswith("#"):
            continue
        head = line.split(":", 1)
        if len(head) == 2 and head[0] and " " not in head[0] and "=" not in head[0] \
                and not head[1].startswith("="):
            current = head[0]
            recipes[current] = (head[1].split("##", 1)[0].split(), [])
        else:
            current = None
    return recipes


def test_every_target_chaining_regenerate_is_wired():
    chaining = {t for t, (prereqs, lines) in _recipes().items()
                if t != "regenerate-runtime-config"
                and ("regenerate-runtime-config" in prereqs
                     or any("$(MAKE) regenerate-runtime-config" in l for l in lines))}
    assert chaining, "found no target chaining regenerate-runtime-config"
    assert chaining <= set(WIRED_TARGETS), sorted(chaining - set(WIRED_TARGETS))


@pytest.mark.parametrize("target", WIRED_TARGETS)
def test_the_check_is_the_last_step_and_not_swallowed(target):
    lines = _recipes()[target][1]
    calls = [i for i, l in enumerate(lines) if "verify-served-runtime-config" in l and not l.startswith("@#")]
    assert len(calls) == 1, f"{target} runs the check {len(calls)} times"
    (i,) = calls
    want = VERIFY_CALL + (" REQUIRE_UI_STACK=1" if target in REQUIRES_UI_STACK else "")
    assert lines[i].strip() == want, f"{target}: {lines[i]!r}"
    if i > 0:
        assert not lines[i - 1].rstrip().endswith("\\"), f"{target}: the check is inside another command"
    regen = [j for j, l in enumerate(lines) if "$(MAKE) regenerate-runtime-config" in l]
    assert all(j < i for j in regen), f"{target}: the check runs before the refresh"
    for later in lines[i + 1:]:
        stripped = later.strip()
        assert stripped.startswith(("@echo", "@#")) or stripped == "@$(MAKE) status", \
            f"{target}: {stripped!r} runs after the check"


@pytest.mark.parametrize("extra,flag", [((), False), (("REQUIRE_UI_STACK=1",), True),
                                        (("REQUIRE_UI_STACK=0",), False)])
def test_the_verify_target_renders_as_valid_shell(tmp_path, extra, flag):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_") and k != "REQUIRE_UI_STACK"}
    env.update(AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull)
    out = subprocess.run(["make", "-n", "verify-served-runtime-config", "DEPLOYMENT_STAGE=staging",
                          "AWS_REGION=us-west-2", "AWS_PROFILE=p", *extra], cwd=DEPLOYMENT_DIR, env=env,
                         capture_output=True, text=True, check=True).stdout
    assert subprocess.run(["sh", "-n"], input=out, capture_output=True, text=True).returncode == 0
    assert "AWS_PROFILE=p .venv/bin/python scripts/verify_served_runtime_config.py" in out
    assert '--stage "staging" --region "us-west-2"' in out
    assert ("--require-ui-stack" in out) is flag


# ── The CMS UI sign-in provider (prompt 366) ──────────────────────────────────
# UI_IDP is resolved as the generator resolves it (review p366 c1 W4): quotes stripped, so a quoted-empty line means
# unset and the served file is not asked for identityProvider.

def _sign_in_config(tmp_path, provider_line):
    cfg = _config(tmp_path, COGNITO_DOMAIN="x.auth.example.test", DMS_API_ENDPOINT=INPUTS["DMS_API"],
                  DMS_UI_CALLBACK_ORIGIN=INPUTS["DMS_UI_ORIGIN"])
    with open(cfg / f"{STAGE}.env", "a") as fh:
        fh.write(provider_line + "\n")


def test_a_quoted_empty_provider_is_unset(tmp_path):
    _sign_in_config(tmp_path, 'CMS_UI_IDENTITY_PROVIDER=""')
    rc, _, _ = _main(tmp_path, World(), _doc())
    assert rc == 0


def test_a_set_provider_requires_identityProvider(tmp_path):
    _sign_in_config(tmp_path, 'CMS_UI_IDENTITY_PROVIDER="ExampleIdP"')
    assert _main(tmp_path, World(), _doc())[0] == 1
    assert _main(tmp_path, World(), _doc(UI_IDP="ExampleIdP"))[0] == 0
