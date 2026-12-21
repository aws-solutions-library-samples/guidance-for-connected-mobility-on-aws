# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""readonly_guard: reads pass, every write is refused before it is sent.

The event-level guard (``install`` / ``install_on_client``) and the process guard
(``install_process_guard``). No test reaches AWS: dummy credentials, no config files, and
an endpoint on a closed local port.
"""

import os
import sys

import boto3
import botocore.session
import pytest
from botocore.stub import Stubber

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import readonly_guard  # noqa: E402


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    for k in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "y")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    yield
    readonly_guard._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None


def _client():
    s = boto3.Session(region_name="us-west-2", aws_access_key_id="x", aws_secret_access_key="y")
    readonly_guard.install(s)
    return s.client("dynamodb")


def test_read_passes():
    c = _client()
    with Stubber(c) as st:
        st.add_response("get_item", {}, {"TableName": "t", "Key": {"k": {"S": "v"}}})
        c.get_item(TableName="t", Key={"k": {"S": "v"}})


WRITES = [
    ("put_item", {"TableName": "t", "Item": {"k": {"S": "v"}}}),
    ("update_item", {"TableName": "t", "Key": {"k": {"S": "v"}}}),
    ("delete_item", {"TableName": "t", "Key": {"k": {"S": "v"}}}),
    ("batch_write_item", {"RequestItems": {"t": [{"DeleteRequest": {"Key": {"k": {"S": "v"}}}}]}}),
    ("execute_statement", {"Statement": "DELETE FROM t WHERE k = 'v'"}),
]


@pytest.mark.parametrize("op, params", WRITES)
def test_writes_refused_even_when_stubbed(op, params):
    c = _client()
    with Stubber(c) as st:
        st.add_response(op, {}, params)  # a stub would accept it; the guard must refuse first
        with pytest.raises(readonly_guard.ReadOnlyViolation):
            getattr(c, op)(**params)


def test_iot_writes_refused():
    s = boto3.Session(region_name="us-west-2", aws_access_key_id="x", aws_secret_access_key="y")
    readonly_guard.install(s)
    iot = s.client("iot")
    with pytest.raises(readonly_guard.ReadOnlyViolation):
        iot.create_keys_and_certificate(setAsActive=True)
    with pytest.raises(readonly_guard.ReadOnlyViolation):
        iot.delete_thing(thingName="x")


# ── process guard ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("op, params", WRITES)
def test_process_guard_refuses_writes_from_a_session_created_afterwards(op, params):
    readonly_guard.install_process_guard()
    c = boto3.Session(region_name="us-west-2").client("dynamodb")
    with pytest.raises(readonly_guard.ReadOnlyViolation):
        getattr(c, op)(**params)


def test_process_guard_covers_clients_created_before_it_and_other_sessions():
    early = botocore.session.get_session().create_client("dynamodb", region_name="us-west-2")
    readonly_guard.install_process_guard()
    with pytest.raises(readonly_guard.ReadOnlyViolation):
        early.put_item(TableName="t", Item={"k": {"S": "v"}})
    with pytest.raises(readonly_guard.ReadOnlyViolation):
        boto3.resource("dynamodb", region_name="us-west-2").Table("t").put_item(Item={"k": "v"})


def test_process_guard_runs_before_a_stubber_already_active():
    """A Stubber activated before the event-level guard short-circuits it; not the process guard."""
    c = boto3.Session(region_name="us-west-2").client("dynamodb")
    with Stubber(c) as st:
        st.add_response("put_item", {}, {"TableName": "t", "Item": {"k": {"S": "v"}}})
        readonly_guard.install_process_guard()
        with pytest.raises(readonly_guard.ReadOnlyViolation):
            c.put_item(TableName="t", Item={"k": {"S": "v"}})


def test_process_guard_lets_reads_through():
    readonly_guard.install_process_guard()
    c = boto3.Session(region_name="us-west-2").client("dynamodb")
    with Stubber(c) as st:
        st.add_response("query", {"Items": [], "Count": 0})
        st.add_response("describe_table", {"Table": {"TableName": "tbl"}})
        assert c.query(TableName="t", KeyConditionExpression="k = :v",
                       ExpressionAttributeValues={":v": {"S": "x"}})["Count"] == 0
        c.describe_table(TableName="tbl")
        st.assert_no_pending_responses()
    iot = boto3.Session(region_name="us-west-2").client("iot")
    with Stubber(iot) as st:
        st.add_response("test_authorization", {"authResults": []})
        iot.test_authorization(authInfos=[{"actionType": "CONNECT", "resources": ["r"]}])


def test_process_guard_is_idempotent_and_reports_itself():
    assert readonly_guard.process_guard_installed() is False
    readonly_guard.install_process_guard()
    readonly_guard.install_process_guard()
    assert readonly_guard.process_guard_installed() is True
    readonly_guard._uninstall_process_guard_for_tests()
    assert readonly_guard.process_guard_installed() is False


@pytest.mark.parametrize("name, read", [
    ("GetItem", True), ("Query", True), ("Scan", True), ("BatchGetItem", True),
    ("DescribeThing", True), ("ListThings", True), ("TestAuthorization", True),
    ("GetCallerIdentity", True), ("PutItem", False), ("UpdateThing", False),
    ("DeleteCertificate", False), ("ExecuteStatement", False), ("TransactWriteItems", False),
    ("CreateKeysAndCertificate", False), ("AttachThingPrincipal", False),
])
def test_read_prefixes(name, read):
    assert readonly_guard._is_read(name) is read


# ── Head* reads (issue 2026-12-06-readonly-guard-refuses-head-object) ──────
# Mutants tried (prompt 34): "Head" removed from READ_PREFIXES → the four admit tests below fail;
# READ_PREFIXES += ("Put",) → test_s3_writes_still_refused fails. test_head_operation_check_catches_a_non_head_method
# is the positive control for test_every_head_operation_is_an_http_head (a POST Head* operation is reported).

S3_WRITES = [
    ("put_object", {"Bucket": "b", "Key": "k", "Body": b"x"}),
    ("delete_object", {"Bucket": "b", "Key": "k"}),
    ("copy_object", {"Bucket": "b", "Key": "k", "CopySource": "b/src"}),
    ("delete_objects", {"Bucket": "b", "Delete": {"Objects": [{"Key": "k"}]}}),
    ("put_object_tagging", {"Bucket": "b", "Key": "k", "Tagging": {"TagSet": []}}),
]


@pytest.mark.parametrize("name", ["HeadObject", "HeadBucket"])
def test_head_operations_are_reads(name):
    assert readonly_guard._is_read(name) is True


def _s3(session):
    return session.client("s3", region_name="us-west-2", endpoint_url="http://127.0.0.1:1")


def test_event_guard_admits_head_object_and_head_bucket():
    s = boto3.Session(region_name="us-west-2", aws_access_key_id="x", aws_secret_access_key="y")
    readonly_guard.install(s)
    c = _s3(s)
    with Stubber(c) as st:
        st.add_response("head_object", {"ContentLength": 3}, {"Bucket": "b", "Key": "k"})
        st.add_response("head_bucket", {}, {"Bucket": "b"})
        assert c.head_object(Bucket="b", Key="k")["ContentLength"] == 3
        c.head_bucket(Bucket="b")
        st.assert_no_pending_responses()


def test_process_guard_admits_head_object():
    readonly_guard.install_process_guard()
    c = _s3(boto3.Session(region_name="us-west-2"))
    with Stubber(c) as st:
        st.add_response("head_object", {"ContentLength": 3}, {"Bucket": "b", "Key": "k"})
        assert c.head_object(Bucket="b", Key="k")["ContentLength"] == 3


@pytest.mark.parametrize("op, params", S3_WRITES)
def test_s3_writes_still_refused(op, params):
    """Admitting Head* must not admit any S3 write, under either guard layer."""
    s = boto3.Session(region_name="us-west-2", aws_access_key_id="x", aws_secret_access_key="y")
    readonly_guard.install(s)
    c = _s3(s)
    with Stubber(c) as st:
        st.add_response(op, {}, params)
        with pytest.raises(readonly_guard.ReadOnlyViolation):
            getattr(c, op)(**params)
    readonly_guard.install_process_guard()
    c2 = _s3(boto3.Session(region_name="us-west-2"))
    with pytest.raises(readonly_guard.ReadOnlyViolation):
        getattr(c2, op)(**params)


def _head_operations(loader):
    out = []
    for svc in loader.list_available_services("service-2"):
        model = loader.load_service_model(svc, "service-2")
        for op, spec in model["operations"].items():
            if op.startswith("Head"):
                out.append((svc, op, spec.get("http", {}).get("method")))
    return out


def test_every_head_operation_is_an_http_head():
    """The "Head" prefix admits every operation whose name starts with Head, in every service botocore
    knows. Today those are s3 HeadObject and HeadBucket (botocore 1.43.21 and 1.43.101, 2026-12-06), both HTTP HEAD.
    A future Head* operation that isn't an HTTP HEAD fails here before the guard admits it."""
    loader = botocore.session.get_session().get_component("data_loader")
    ops = _head_operations(loader)
    assert ("s3", "HeadObject", "HEAD") in ops and ("s3", "HeadBucket", "HEAD") in ops
    assert [o for o in ops if o[2] != "HEAD"] == []


def test_head_operation_check_catches_a_non_head_method():
    """Positive control for the test above: a model whose Head* operation is a POST is reported."""
    class _Loader:
        def list_available_services(self, _kind):
            return ["fake"]

        def load_service_model(self, _svc, _kind):
            return {"operations": {"HeadlessDelete": {"http": {"method": "POST"}},
                                   "HeadThing": {"http": {"method": "HEAD"}}}}
    ops = _head_operations(_Loader())
    assert [o for o in ops if o[2] != "HEAD"] == [("fake", "HeadlessDelete", "POST")]


# ── FilterLogEvents reads (spec 2026-12-07-retire-cms-fleet-model T3.1) ────
# retire_model.py --check list 6 reads the processor's check-in log through
# FilterLogEvents to resolve VINs seen in the last 24 h. The admission is
# exact (``READ_EXACT``), not a ``Filter`` prefix match: a future ``Filter*``
# write operation must still be refused. Modelled on the Head* test above.

def _filter_operations(loader):
    out = []
    for svc in loader.list_available_services("service-2"):
        model = loader.load_service_model(svc, "service-2")
        for op, spec in model["operations"].items():
            if op.startswith("Filter"):
                out.append((svc, op, spec.get("http", {}).get("method")))
    return out


def test_every_filter_operation_is_filter_log_events():
    """FilterLogEvents is the only ``Filter*`` operation botocore knows today
    (botocore 1.43.21+, 2026-12-09). Any future ``Filter*`` operation that isn't
    FilterLogEvents fails here first — the guard treats ``Filter`` as a write
    prefix, so a new write Filter* would need a deliberate admission."""
    loader = botocore.session.get_session().get_component("data_loader")
    ops = _filter_operations(loader)
    # Pin the current fact: FilterLogEvents is the only Filter* operation.
    assert ops == [("logs", "FilterLogEvents", "POST")], (
        f"botocore now lists Filter* operations other than FilterLogEvents: {ops}. "
        "The guard admits only FilterLogEvents exactly; review the new op and decide "
        "whether to admit it in READ_EXACT or refuse it."
    )


def test_filter_log_events_is_a_read():
    """FilterLogEvents is in READ_EXACT and ``_is_read`` admits it."""
    assert readonly_guard._is_read("FilterLogEvents") is True


def test_filter_prefix_write_still_refused():
    """A synthetic ``Filter*`` operation other than FilterLogEvents is NOT
    admitted. ``FilterLogEvents`` is the only real ``Filter*`` operation today
    (test above pins this), so we use the synthetic name ``FilterAndPurge`` to
    prove the admission is exact, not a prefix (security review S1). Mutant:
    adding ``"Filter"`` to READ_PREFIXES would make this test fail."""
    assert readonly_guard._is_read("FilterAndPurge") is False
    assert readonly_guard._is_read("FilterBuckets") is False
    assert readonly_guard._is_read("FilterApply") is False


def test_filter_log_events_admitted_through_event_guard():
    """FilterLogEvents goes through the before-call guard as a read (Stubber)."""
    s = boto3.Session(region_name="us-west-2", aws_access_key_id="x", aws_secret_access_key="y")
    readonly_guard.install(s)
    c = s.client("logs", region_name="us-west-2", endpoint_url="http://127.0.0.1:1")
    with Stubber(c) as st:
        st.add_response(
            "filter_log_events",
            {"events": []},
            {"logGroupName": "lg", "filterPattern": "p"},
        )
        resp = c.filter_log_events(logGroupName="lg", filterPattern="p")
        assert resp["events"] == []
        st.assert_no_pending_responses()


def test_filter_log_events_admitted_through_process_guard():
    """FilterLogEvents goes through the process guard as a read."""
    readonly_guard.install_process_guard()
    try:
        c = boto3.Session(region_name="us-west-2").client(
            "logs", region_name="us-west-2", endpoint_url="http://127.0.0.1:1"
        )
        with Stubber(c) as st:
            st.add_response("filter_log_events", {"events": []}, {"logGroupName": "lg"})
            c.filter_log_events(logGroupName="lg")
    finally:
        readonly_guard._uninstall_process_guard_for_tests()


def test_logs_writes_still_refused():
    """Admitting FilterLogEvents must NOT admit any logs write. The two layers
    (session-level and process) both refuse."""
    s = boto3.Session(region_name="us-west-2", aws_access_key_id="x", aws_secret_access_key="y")
    readonly_guard.install(s)
    c = s.client("logs", region_name="us-west-2", endpoint_url="http://127.0.0.1:1")
    with pytest.raises(readonly_guard.ReadOnlyViolation):
        c.put_log_events(
            logGroupName="lg",
            logStreamName="s",
            logEvents=[{"timestamp": 0, "message": "m"}],
        )
    readonly_guard.install_process_guard()
    try:
        c2 = boto3.Session(region_name="us-west-2").client(
            "logs", region_name="us-west-2", endpoint_url="http://127.0.0.1:1"
        )
        with pytest.raises(readonly_guard.ReadOnlyViolation):
            c2.create_log_group(logGroupName="lg")
    finally:
        readonly_guard._uninstall_process_guard_for_tests()
def test_test_uninstall_leaves_no_guard_on_the_default_session():
    """After ``_uninstall_process_guard_for_tests`` a write through the default session works.

    Mutant caught: drop the DEFAULT_SESSION unregister (the event handler stays and
    put_item raises ReadOnlyViolation in every later test).
    """
    readonly_guard.install_process_guard()
    readonly_guard._uninstall_process_guard_for_tests()
    assert not readonly_guard.process_guard_installed()
    client = boto3.client("dynamodb", region_name="us-west-2",
                          aws_access_key_id="x", aws_secret_access_key="x")
    with Stubber(client) as stub:
        stub.add_response("put_item", {}, {"TableName": "t", "Item": {"k": {"S": "v"}}})
        client.put_item(TableName="t", Item={"k": {"S": "v"}})
        stub.assert_no_pending_responses()


def test_test_uninstall_tolerates_a_fake_default_session(monkeypatch):
    """Other tests set ``boto3.DEFAULT_SESSION`` to a fake whose ``events`` has no ``unregister``.

    The uninstall must not raise there: in a full ``deployment/`` run it raised
    ``AttributeError`` from every later test's autouse cleanup fixture (~700 setup errors).
    Mutant caught: call ``DEFAULT_SESSION.events.unregister`` unconditionally.
    """
    class _Events:
        def register(self, *a, **k):
            pass

    class _FakeSession:
        events = _Events()

    monkeypatch.setattr(boto3, "DEFAULT_SESSION", _FakeSession())
    readonly_guard._uninstall_process_guard_for_tests()  # must not raise
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", object())
    readonly_guard._uninstall_process_guard_for_tests()
