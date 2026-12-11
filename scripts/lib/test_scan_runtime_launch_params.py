"""Tests for scan_runtime_launch_params.

Uses fake boto3-shaped dicts injected via a stub ecs client — no AWS calls.
Every fixture assembles PEM-header shape at runtime from parts so this test
source file does not itself carry PEM-header substrings (which would trip
static secret scanners for no reason — the scanner-under-test looks at ECS
API responses, never at this file).
"""
from __future__ import annotations

import pathlib
import sys
from unittest.mock import MagicMock

# Add scripts/lib to sys.path so the target module can be imported
_LIB = pathlib.Path(__file__).parent
sys.path.insert(0, str(_LIB))

import scan_runtime_launch_params as _srl  # noqa: E402 (module reference for monkeypatching)

from scan_runtime_launch_params import (  # noqa: E402
    Finding,
    ScanConfig,
    classify_env,
    format_report,
    main,
    scan_running_tasks,
    scan_task_definitions,
    _scan_env_list,
)


# ── Fixtures assembled at runtime ─────────────────────────────────────────
_DASH5 = "-" * 5
_PEM_TYPE_PRIV = "PRIVATE KEY"
_PEM_TYPE_CERT = "CERTIFICATE"


def _pem(kind_prefix: str, type_: str) -> str:
    """Assemble a PEM-header shape without embedding the literal string."""
    header_type = f"{kind_prefix}{type_}".strip()
    return (
        f"{_DASH5}BEGIN {header_type}{_DASH5}\n"
        "AAAA\n"
        f"{_DASH5}END {header_type}{_DASH5}"
    )


FAKE_PEM_RSA = _pem("RSA ", _PEM_TYPE_PRIV)
FAKE_PEM_EC = _pem("EC ", _PEM_TYPE_PRIV)
FAKE_PEM_ENCRYPTED = _pem("ENCRYPTED ", _PEM_TYPE_PRIV)
FAKE_CERT_HEADER = _pem("", _PEM_TYPE_CERT)

# Fake AWS access-key-shape prefixes — shape only, never real credentials.
# Assembled from parts to keep this test file from carrying literal prefixes.
_FAKE_ACCESS_TAIL = "IOSFODNN7EXAMPLE"
FAKE_AKIA = "AK" + "IA" + _FAKE_ACCESS_TAIL
FAKE_ASIA = "AS" + "IA" + _FAKE_ACCESS_TAIL


# ── Unit tests for classify_env ────────────────────────────────────────────


def test_classify_env_pem_value_flagged():
    r = classify_env("fwe-agent", "PRIVATE_KEY", FAKE_PEM_RSA)
    assert r is not None
    assert "PEM private-key block" in r


def test_classify_env_certificate_value_flagged():
    r = classify_env("fwe-agent", "SOMETHING", FAKE_CERT_HEADER)
    assert r is not None
    assert "certificate" in r.lower()


def test_classify_env_ec_variant_pem_flagged():
    assert classify_env("x", "K", FAKE_PEM_EC) is not None


def test_classify_env_encrypted_variant_pem_flagged():
    assert classify_env("x", "K", FAKE_PEM_ENCRYPTED) is not None


def test_classify_env_akia_shape_flagged():
    assert classify_env("x", "AWS_KEY", FAKE_AKIA) is not None
    assert classify_env("x", "AWS_KEY", FAKE_ASIA) is not None


def test_classify_env_secret_named_empty_still_flagged():
    # Even an empty value with a secret-shaped name is a finding — that shape
    # is the whole reason task-override delivery is unsafe.
    assert classify_env("fwe-agent", "PRIVATE_KEY", "") is not None
    assert classify_env("fwe-agent", "CERTIFICATE", "") is not None
    assert classify_env("api", "API_KEY", "") is not None
    assert classify_env("api", "PASSWORD", "") is not None


def test_classify_env_case_insensitive_secret_name():
    assert classify_env("x", "private_key", "") is not None
    assert classify_env("x", "private-key", "") is not None
    assert classify_env("x", "Certificate", "") is not None


def test_classify_env_benign_name_and_value_clean():
    assert classify_env("worker", "SIM_ID", "abcd-1234") is None
    assert classify_env("worker", "AWS_REGION", "us-west-2") is None
    assert classify_env("worker", "DEPLOYMENT_STAGE", "staging") is None


def test_classify_env_lowercase_pem_marker_does_NOT_match():
    # PEM headers per RFC 7468 are always upper-case; a lowercased header
    # inside a legit doc string should not false-positive.
    lowered = FAKE_PEM_RSA.lower()
    assert classify_env("x", "DOCSTRING", f"This describes {lowered} format") is None


# ── _scan_env_list allowed_names honors legit exceptions ───────────────────


def test_scan_env_list_allowed_name_bypassed():
    # Use a name that IS secret-shaped (PASSWORD) so we know the bypass is what
    # exempted it, not the base rule.
    envs = [{"name": "PASSWORD", "value": ""}]
    result = list(_scan_env_list(envs, "c", {"PASSWORD"}))
    assert result == []


def test_scan_env_list_not_allowed_still_hits():
    envs = [{"name": "PASSWORD", "value": ""}]
    result = list(_scan_env_list(envs, "c", set()))
    assert len(result) == 1


# ── Integration tests with a stub ecs client ────────────────────────────────


def _stub_ecs_with_task_def(env_vars: list[dict], cname: str = "worker"):
    ecs = MagicMock()
    ecs.get_paginator.return_value.paginate.return_value = iter([
        {"taskDefinitionArns": ["arn:aws:ecs:us-west-2:123:task-definition/fam:1"]}
    ])
    ecs.describe_task_definition.return_value = {
        "taskDefinition": {
            "revision": 1,
            "containerDefinitions": [{
                "name": cname,
                "environment": env_vars,
            }],
        }
    }
    return ecs


def test_scan_task_definitions_flags_baked_in_pem():
    ecs = _stub_ecs_with_task_def([
        {"name": "PRIVATE_KEY", "value": FAKE_PEM_RSA},
    ])
    findings = scan_task_definitions(ecs, ScanConfig(include_inactive=False))
    assert len(findings) == 1
    assert findings[0].where == "taskdef"
    assert findings[0].env_name == "PRIVATE_KEY"


def test_scan_task_definitions_clean_when_no_secrets():
    ecs = _stub_ecs_with_task_def([
        {"name": "AWS_REGION", "value": "us-west-2"},
        {"name": "STAGE", "value": "staging"},
    ])
    findings = scan_task_definitions(ecs, ScanConfig(include_inactive=False))
    assert findings == []


def _stub_ecs_with_running_task(env_vars: list[dict], cname: str = "fwe-agent"):
    ecs = MagicMock()

    def get_paginator(op_name):
        m = MagicMock()
        if op_name == "list_clusters":
            m.paginate.return_value = iter([
                {"clusterArns": ["arn:aws:ecs:us-west-2:123:cluster/c"]}
            ])
        elif op_name == "list_tasks":
            m.paginate.return_value = iter([
                {"taskArns": ["arn:aws:ecs:us-west-2:123:task/c/abcd"]}
            ])
        else:
            m.paginate.return_value = iter([{}])
        return m

    ecs.get_paginator.side_effect = get_paginator
    ecs.describe_tasks.return_value = {
        "tasks": [{
            "taskArn": "arn:aws:ecs:us-west-2:123:task/c/abcd",
            "overrides": {
                "containerOverrides": [{
                    "name": cname,
                    "environment": env_vars,
                }],
            },
        }]
    }
    return ecs


def test_scan_running_tasks_flags_pem_in_override():
    ecs = _stub_ecs_with_running_task([
        {"name": "PRIVATE_KEY", "value": FAKE_PEM_RSA},
        {"name": "CERTIFICATE", "value": FAKE_CERT_HEADER},
    ])
    findings = scan_running_tasks(ecs, ScanConfig())
    assert len(findings) == 2
    names = sorted(f.env_name for f in findings)
    assert names == ["CERTIFICATE", "PRIVATE_KEY"]
    for f in findings:
        assert f.where == "runtime-override"


def test_scan_running_tasks_clean_when_only_benign_env():
    ecs = _stub_ecs_with_running_task([
        {"name": "SIM_ID", "value": "abc-123"},
    ])
    findings = scan_running_tasks(ecs, ScanConfig())
    assert findings == []


def test_stage_filter_excludes_non_matching_arns():
    """A running task in a cluster whose ARN doesn't match --stage-filter is skipped."""
    ecs = MagicMock()

    def get_paginator(op_name):
        m = MagicMock()
        if op_name == "list_clusters":
            m.paginate.return_value = iter([
                {"clusterArns": ["arn:aws:ecs:us-west-2:123:cluster/prod-cluster"]}
            ])
        else:
            m.paginate.return_value = iter([])
        return m

    ecs.get_paginator.side_effect = get_paginator
    ecs.describe_tasks.side_effect = AssertionError("should not be called")
    findings = scan_running_tasks(ecs, ScanConfig(stage_filter="staging"))
    assert findings == []


# ── Format & exit-code smoke ────────────────────────────────────────────────


def test_format_report_clean_message():
    assert "OK" in format_report([])


def test_format_report_includes_remediation():
    f = Finding(
        where="runtime-override",
        task_arn="arn:aws:ecs:us-west-2:123:task/x/y",
        revision=None,
        container="fwe-agent",
        env_name="PRIVATE_KEY",
        reason="pem",
    )
    r = format_report([f])
    assert "FAIL" in r
    assert "Secrets Manager" in r
    assert "PRIVATE_KEY" in r
    # And NEVER contains the fixture value itself
    assert FAKE_PEM_RSA not in r


def test_format_report_never_echoes_value():
    """The report renders only names/reasons, not values."""
    f = Finding(
        where="runtime-override",
        task_arn="task-x",
        revision=None,
        container="c",
        env_name="PRIVATE_KEY",
        reason="pem",
    )
    r = format_report([f])
    # No PEM-header substring should ever appear in the report.
    assert f"{_DASH5}BEGIN" not in r


# ── Critical: pipeline-level no-echo test ─────────────────────────────────
# Guards against four echo mutations identified in the cycle-2 review:
#   1. certificate-branch echo:    classify_env returns f"PEM certificate block in env value {value}"
#   2. AKIA echo:                  classify_env returns f"AWS access-key ID shape in env value {value}"
#   3. task-def container=str(c):  scan_task_definitions builds Finding(container=str(c))
#   4. value[-40:] tail echo:      classify_env returns f"PEM private-key block in env value {value[-40:]}"
#
# A PEM private key, a PEM certificate, and an AKIA-shaped value are injected
# via BOTH the running-task stub and the task-definition stub (giving
# list_task_definitions one ARN so the task-def scan path is actually exercised).
# No output channel (format_report, main([]), main(['--json'])) may contain any
# PEM marker ('-----'), 'PRIVATE KEY', 'CERTIFICATE-----', either unique body
# token, or the AKIA value.

_UNIQUE_TOKEN = "XUNIQTESTBODY9876XUNIQ"       # private-key PEM body (22 chars)
_UNIQUE_CERT_TOKEN = "XUNIQCERTBODY4321XUNIQ"  # certificate PEM body (22 chars)
_FAKE_AKIA_NOECHO = "AKIA" + "NOECHOTESTZZZ911"  # AKIA-shaped value (AKIA + 16 alnum = 20 chars)


def _pem_with_unique_token() -> str:
    """A PEM RSA private-key-shaped value whose body is _UNIQUE_TOKEN."""
    return (
        f"{_DASH5}BEGIN RSA {_PEM_TYPE_PRIV}{_DASH5}\n"
        f"{_UNIQUE_TOKEN}\n"
        f"{_DASH5}END RSA {_PEM_TYPE_PRIV}{_DASH5}"
    )


def _pem_with_cert_token() -> str:
    """A PEM certificate-shaped value whose body is _UNIQUE_CERT_TOKEN."""
    return (
        f"{_DASH5}BEGIN {_PEM_TYPE_CERT}{_DASH5}\n"
        f"{_UNIQUE_CERT_TOKEN}\n"
        f"{_DASH5}END {_PEM_TYPE_CERT}{_DASH5}"
    )


def _stub_ecs_combined_secrets(secret_envs: list[dict]) -> MagicMock:
    """ECS stub covering BOTH task-definition and running-task scans.

    list_task_definitions returns one ARN so scan_task_definitions calls
    describe_task_definition; previously the page was {} so the task-def path
    (and the container=str(c) mutation) was never exercised.
    """
    ecs = MagicMock()

    def get_paginator(op_name):
        m = MagicMock()
        if op_name == "list_clusters":
            m.paginate.return_value = iter([
                {"clusterArns": ["arn:aws:ecs:us-west-2:123:cluster/noecho-c"]}
            ])
        elif op_name == "list_tasks":
            m.paginate.return_value = iter([
                {"taskArns": ["arn:aws:ecs:us-west-2:123:task/noecho-c/task1"]}
            ])
        elif op_name == "list_task_definitions":
            m.paginate.return_value = iter([
                {"taskDefinitionArns": [
                    "arn:aws:ecs:us-west-2:123:task-definition/noecho-iotkey:1"
                ]}
            ])
        else:
            m.paginate.return_value = iter([{}])
        return m

    ecs.get_paginator.side_effect = get_paginator
    ecs.describe_tasks.return_value = {
        "tasks": [{
            "taskArn": "arn:aws:ecs:us-west-2:123:task/noecho-c/task1",
            "overrides": {
                "containerOverrides": [{
                    "name": "fwe-agent",
                    "environment": secret_envs,
                }],
            },
        }]
    }
    ecs.describe_task_definition.return_value = {
        "taskDefinition": {
            "revision": 1,
            "containerDefinitions": [{
                "name": "cert-init",
                "environment": secret_envs,
            }],
        }
    }
    return ecs


def _assert_no_secret_in_text(text: str, label: str) -> None:
    """Assert that *text* contains none of the three injected secret materials."""
    assert _DASH5 not in text, \
        f"PEM marker ('-----') must not appear in {label}"
    assert _PEM_TYPE_PRIV not in text, \
        f"'PRIVATE KEY' must not appear in {label}"
    assert ("CERTIFICATE" + _DASH5) not in text, \
        f"'CERTIFICATE-----' (PEM marker) must not appear in {label}"
    assert _UNIQUE_TOKEN not in text, \
        f"private-key body token must not appear in {label}"
    assert _UNIQUE_CERT_TOKEN not in text, \
        f"certificate body token must not appear in {label}"
    assert _FAKE_AKIA_NOECHO not in text, \
        f"AKIA value must not appear in {label}"


def test_pipeline_never_echoes_key_material(capsys, monkeypatch):
    """Full pipeline — PEM cert, PEM private key and AKIA injected via both task-def
    and running-task stubs must not reach any output channel.

    Covers all four cycle-2 survivor mutations and guards both scan paths.
    Positive control: main() exits 2 and its output names env=PRIVATE_KEY,
    env=CERTIFICATE and 'taskdef' (confirming the task-def scan fired).
    """
    pem_priv = _pem_with_unique_token()
    pem_cert = _pem_with_cert_token()

    secret_envs = [
        {"name": "PRIVATE_KEY", "value": pem_priv},
        {"name": "CERTIFICATE", "value": pem_cert},
        {"name": "ACCESS_KEY",  "value": _FAKE_AKIA_NOECHO},
    ]

    ecs = _stub_ecs_combined_secrets(secret_envs)

    # Path 1a: running-task scan → format_report
    rt_findings = scan_running_tasks(ecs, ScanConfig())
    assert len(rt_findings) >= 2, "expected at least 2 running-task findings"
    _assert_no_secret_in_text(format_report(rt_findings), "format_report(running-task)")

    # Path 1b: task-definition scan → format_report
    td_findings = scan_task_definitions(ecs, ScanConfig(include_inactive=False))
    assert len(td_findings) >= 2, "expected at least 2 task-def findings"
    _assert_no_secret_in_text(format_report(td_findings), "format_report(task-def)")

    # Paths 2 & 3: main() with monkeypatched boto3.client
    def _fake_client(service, **_kw):
        if service == "ecs":
            return ecs
        raise AssertionError(f"unexpected service: {service!r}")

    class _FakeBoto3:
        @staticmethod
        def client(service, **kw):
            return _fake_client(service, **kw)

    monkeypatch.setattr(_srl, "boto3", _FakeBoto3())

    rc = main([])
    assert rc == 2, f"main() must return 2 when findings exist; got {rc}"
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    for channel, text in (("stdout", captured.out), ("stderr", captured.err)):
        _assert_no_secret_in_text(text, f"main([]) {channel}")
    # Positive control: report names the sensitive env vars and the task-def path
    assert "env=PRIVATE_KEY" in combined, "main() output must name env=PRIVATE_KEY"
    assert "env=CERTIFICATE" in combined, "main() output must name env=CERTIFICATE"
    assert "taskdef" in combined, "main() output must reference taskdef scan path"

    main(["--json"])
    captured = capsys.readouterr()
    for channel, text in (("stdout", captured.out), ("stderr", captured.err)):
        _assert_no_secret_in_text(text, f"main(['--json']) {channel}")



# ── scan_certificate_table ────────────────────────────────────────────────


from scan_runtime_launch_params import scan_certificate_table  # noqa: E402


def _stub_ddb_scan(pages_by_field: dict):
    """Return a stub DynamoDB client.

    *pages_by_field* maps field_name → list of (count, has_last_key) tuples,
    one entry per paginated response.  If absent a single page with count=0 is
    returned.

    The stub asserts that every call passes ``Select=COUNT``, the exact
    ``FilterExpression="attribute_exists(#f)"`` expression, and no
    ``ProjectionExpression`` or ``AttributesToGet`` that would cause values to
    be returned despite the COUNT intent (spec D8).
    """
    call_counts: dict[str, int] = {}

    def _scan(**kwargs):
        # ── Warning-1 property assertions ─────────────────────────────────
        assert kwargs.get("Select") == "COUNT", (
            f"scan_certificate_table must pass Select=COUNT; got {kwargs.get('Select')!r}"
        )
        assert kwargs.get("FilterExpression") == "attribute_exists(#f)", (
            f"expected FilterExpression='attribute_exists(#f)'; "
            f"got {kwargs.get('FilterExpression')!r}"
        )
        assert "ProjectionExpression" not in kwargs, (
            "ProjectionExpression must not be passed alongside Select=COUNT"
        )
        assert "AttributesToGet" not in kwargs, (
            "AttributesToGet must not be passed alongside Select=COUNT"
        )
        # ── Fixture logic ──────────────────────────────────────────────────
        fn = kwargs["ExpressionAttributeNames"]["#f"]
        idx = call_counts.get(fn, 0)
        call_counts[fn] = idx + 1
        pages = pages_by_field.get(fn, [(0, False)])
        if idx >= len(pages):
            return {"Count": 0}
        count, has_next = pages[idx]
        resp: dict = {"Count": count}
        if has_next:
            resp["LastEvaluatedKey"] = {"vehicleId": {"S": f"tok-{fn}-{idx}"}}
        return resp

    client = MagicMock()
    client.scan.side_effect = _scan
    return client


def test_scan_certificate_table_returns_all_four_fields():
    ddb = _stub_ddb_scan({
        "certificatePem": [(5, False)],
        "privateKey": [(5, False)],
        "pendingCertificatePem": [(0, False)],
        "pendingPrivateKey": [(0, False)],
    })
    result = scan_certificate_table(ddb, "cms-staging-storage-vehicle-certificates")
    assert result == {
        "certificatePem": 5,
        "privateKey": 5,
        "pendingCertificatePem": 0,
        "pendingPrivateKey": 0,
    }


def test_scan_certificate_table_zero_counts():
    ddb = _stub_ddb_scan({})
    result = scan_certificate_table(ddb, "some-table")
    assert result == {
        "certificatePem": 0,
        "privateKey": 0,
        "pendingCertificatePem": 0,
        "pendingPrivateKey": 0,
    }


def test_scan_certificate_table_paginates_to_completion():
    """Counts accumulate across multiple pages."""
    # certificatePem: page0 has 10 rows + continuation, page1 has 12 rows, done.
    ddb = _stub_ddb_scan({
        "certificatePem": [(10, True), (12, False)],
        "privateKey": [(22, False)],
        "pendingCertificatePem": [(0, False)],
        "pendingPrivateKey": [(0, False)],
    })
    result = scan_certificate_table(ddb, "t")
    assert result["certificatePem"] == 22
    assert result["privateKey"] == 22


def test_scan_certificate_table_pagination_uses_last_evaluated_key():
    """The continuation token is forwarded as ExclusiveStartKey on the next call."""
    received_keys: list = []

    def _scan(**kwargs):
        received_keys.append(kwargs.get("ExclusiveStartKey"))
        # Page 0: count=1, has continuation; Page 1: count=1, done.
        if len(received_keys) == 1:
            return {"Count": 1, "LastEvaluatedKey": {"vehicleId": {"S": "tok1"}}}
        return {"Count": 1}

    client = MagicMock()
    client.scan.side_effect = _scan
    result = scan_certificate_table(client, "t")
    # First call: no continuation key.
    assert received_keys[0] is None
    # Second call: the continuation key from page 0.
    assert received_keys[1] == {"vehicleId": {"S": "tok1"}}
    # Total count for the one field iterated first.
    first_field = next(iter(result))
    assert result[first_field] == 2


def test_scan_certificate_table_error_propagates():
    """A DynamoDB error is NOT swallowed — callers must NOT treat it as no-plaintext."""
    from botocore.exceptions import ClientError

    client = MagicMock()
    client.scan.side_effect = ClientError(
        {"Error": {"Code": "ResourceNotFoundException", "Message": "table gone"}},
        "Scan",
    )
    try:
        scan_certificate_table(client, "missing-table")
        assert False, "expected ClientError to propagate"
    except ClientError:
        pass  # correct: fail-closed


# ── Warning-1 mutation sentinels ───────────────────────────────────────────
# These tests confirm the stub catches the two mutations the reviewer named:
#   (a) Select set to ALL_ATTRIBUTES instead of COUNT
#   (b) FilterExpression flipped to attribute_not_exists
# They work by calling scan_certificate_table against a stub that has NO
# assertions (a plain MagicMock) and checking the value passed to .scan().
# The real-assertion stub (_stub_ddb_scan) makes every other table test also
# cover these properties, but we want an explicit, named test for each.


def test_scan_certificate_table_passes_select_count():
    """scan_certificate_table must pass Select=COUNT to every Scan call.

    Mutation sentinel: changing Count → ALL_ATTRIBUTES in the implementation
    would make the stub (which asserts Select=COUNT) raise AssertionError, so
    any test using _stub_ddb_scan catches it.  This test makes the property
    explicit and named so the mutation record can reference it.
    """
    received_kwargs: list = []

    def _capturing_scan(**kwargs):
        received_kwargs.append(kwargs)
        return {"Count": 0}

    client = MagicMock()
    client.scan.side_effect = _capturing_scan
    scan_certificate_table(client, "t")
    assert received_kwargs, "no scan calls recorded"
    for call_kw in received_kwargs:
        assert call_kw.get("Select") == "COUNT", (
            f"expected Select=COUNT on every Scan call; got {call_kw.get('Select')!r}"
        )


def test_scan_certificate_table_passes_attribute_exists_filter():
    """scan_certificate_table must pass FilterExpression='attribute_exists(#f)'.

    Mutation sentinel: flipping to attribute_not_exists would make the test
    fail here, and also cause the function to count rows that *lack* the
    field — the opposite of what D8 requires.
    """
    received_kwargs: list = []

    def _capturing_scan(**kwargs):
        received_kwargs.append(kwargs)
        return {"Count": 0}

    client = MagicMock()
    client.scan.side_effect = _capturing_scan
    scan_certificate_table(client, "t")
    assert received_kwargs, "no scan calls recorded"
    for call_kw in received_kwargs:
        assert call_kw.get("FilterExpression") == "attribute_exists(#f)", (
            f"expected FilterExpression='attribute_exists(#f)'; "
            f"got {call_kw.get('FilterExpression')!r}"
        )
        assert "ProjectionExpression" not in call_kw, (
            "ProjectionExpression must not be passed — it would return field values"
        )
        assert "AttributesToGet" not in call_kw, (
            "AttributesToGet must not be passed — it would return field values"
        )
