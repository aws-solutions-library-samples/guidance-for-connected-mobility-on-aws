# SPDX-License-Identifier: Apache-2.0
"""``ReleaseCandidatePublished`` (prompt 338, spec 2026-12-15-ota-rc-published-event).

One event per successful QA publish, carrying exactly the SDV SiL runner's run input; nothing for a DEV publish or
any refused publish; the publish never fails because of the event.
"""
from __future__ import annotations

import json

import pytest

from services.ota import api, rc_events
from services.ota import transitions as t
from services.ota.tests.fakes import OPERATOR_A, RELEASE_A, TARGETS, api_event, bundle_row, catalog_row

BID, VER = "meridian-m1", "5.0.0-rc"
PUBLISH = ("POST", f"{api.P}/bundles/{{bundleId}}/versions/{{version}}/publish")


@pytest.fixture
def sent(deps):
    """Every detail handed to the bus, with the bundle row's status at that moment."""
    out: list[dict] = []

    def put(detail: dict) -> None:
        out.append({"detail": detail, "rowStatus": deps.bundles.item(bundleId=BID, version=VER)["status"]})
    deps.release_events = put
    return out


def _lines(capsys) -> list[dict]:
    return [json.loads(x) for x in capsys.readouterr().out.splitlines()
            if x.startswith("{") and '"ota_rc_event"' in x]


# ── sent ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("start", ["DRAFT", "DEV"])
def test_qa_publish_sends_exactly_one_event_with_the_runner_input(deps, sent, start, capsys):
    deps.bundles.seed(bundle_row(start))
    release = t.publish_rc(deps, RELEASE_A, BID, VER, "QA")
    row = deps.bundles.item(bundleId=BID, version=VER)
    assert len(sent) == 1
    assert sent[0]["detail"] == {
        "bundleId": BID, "bundleVersion": VER, "manifestSha256": release["manifestSha256"],
        "thingTypeName": row["model"], "suiteCommit": "c0ffee1",
        "suites": ["happy-path", "power-loss", "bad-signature"]}
    assert sent[0]["detail"]["manifestSha256"] == row["rcManifestSha256"]
    assert tuple(sent[0]["detail"]) == rc_events.DETAIL_FIELDS
    assert [ln["outcome"] for ln in _lines(capsys)] == ["sent"]


def test_event_is_sent_only_after_the_row_write(deps, sent):
    deps.bundles.seed(bundle_row("DRAFT"))
    t.publish_rc(deps, RELEASE_A, BID, VER, "QA")
    assert sent[0]["rowStatus"] == "QA", "the bus saw the event before the row was QA"


def test_suite_commit_is_the_last_allowed_commit(deps, sent):
    deps.gate_config = dict(deps.gate_config, allowedSuiteCommits=["aaaaaaa", "bbbbbbb"])
    deps.bundles.seed(bundle_row("DRAFT"))
    t.publish_rc(deps, RELEASE_A, BID, VER, "QA")
    assert sent[0]["detail"]["suiteCommit"] == "bbbbbbb"


def test_suites_are_distinct_in_gate_order(deps, sent):
    deps.gate_config = dict(deps.gate_config, requiredSuites=["power-loss", "happy-path", "power-loss", ""])
    deps.bundles.seed(bundle_row("DRAFT"))
    t.publish_rc(deps, RELEASE_A, BID, VER, "QA")
    assert sent[0]["detail"]["suites"] == ["power-loss", "happy-path"]


def test_build_failure_does_not_fail_the_publish(deps, sent, capsys, monkeypatch):
    def boom(*_a, **_k):
        raise KeyError("manifestSha256")
    monkeypatch.setattr(rc_events, "build_detail", boom)
    deps.bundles.seed(bundle_row("DRAFT"))
    t.publish_rc(deps, RELEASE_A, BID, VER, "QA")
    assert deps.bundles.item(bundleId=BID, version=VER)["status"] == "QA" and sent == []
    assert [ln["outcome"] for ln in _lines(capsys)] == ["failed"]


# ── nothing sent ─────────────────────────────────────────────────────────────

def test_dev_publish_sends_nothing(deps, sent, capsys):
    deps.bundles.seed(bundle_row("DRAFT"))
    t.publish_rc(deps, RELEASE_A, BID, VER, "DEV")
    assert sent == [] and _lines(capsys) == []


def _refused(deps, sent, channel="QA", actor=RELEASE_A, version=VER):
    with pytest.raises(t.OtaRefused):
        t.publish_rc(deps, actor, BID, version, channel)
    assert sent == [], "a refused publish sent ReleaseCandidatePublished"


@pytest.mark.parametrize("channel", ["PROD", "qa", "", None])
def test_refused_channel_sends_nothing(deps, sent, channel):
    deps.bundles.seed(bundle_row("DRAFT"))
    _refused(deps, sent, channel=channel)


def test_refused_non_rc_version_sends_nothing(deps, sent):
    deps.bundles.seed(bundle_row("DRAFT", version="5.0.0"))
    _refused(deps, sent, version="5.0.0")


@pytest.mark.parametrize("version", ["1000.0.0-rc", "2026.12.0-rc", "5.0.0-hotfix-rc", "5.0-rc", "v5.0.0-rc"])
def test_qa_version_the_runner_refuses_is_refused_before_any_write(deps, sent, version):
    deps.bundles.seed(bundle_row("DRAFT", version=version))
    with pytest.raises(t.TransitionRefused) as e:
        t.publish_rc(deps, RELEASE_A, BID, version, "QA")
    assert e.value.code == "NOT_RC"
    assert sent == [] and deps.bundles.item(bundleId=BID, version=version)["status"] == "DRAFT"


def test_dev_publish_keeps_any_rc_version(deps, sent):
    deps.bundles.seed(bundle_row("DRAFT", version="2026.12.0-rc"))
    t.publish_rc(deps, RELEASE_A, BID, "2026.12.0-rc", "DEV")
    assert deps.bundles.item(bundleId=BID, version="2026.12.0-rc")["status"] == "DEV"


def test_refused_wrong_group_sends_nothing(deps, sent):
    deps.bundles.seed(bundle_row("DRAFT"))
    _refused(deps, sent, actor=OPERATOR_A)


@pytest.mark.parametrize("status", ["QA", "PROD_REQUESTED", "PROD"])
def test_refused_illegal_transition_sends_nothing(deps, sent, status):
    deps.bundles.seed(bundle_row(status))
    _refused(deps, sent)


def test_refused_missing_bundle_sends_nothing(deps, sent):
    _refused(deps, sent)


def test_refused_unbuildable_manifest_sends_nothing(deps, sent):
    deps.bundles.seed(bundle_row("DRAFT", installOrder=["BMS"]))
    _refused(deps, sent)


def test_refused_catalog_row_sends_nothing(deps, sent):
    deps.catalog.seed(catalog_row(TARGETS[0], size=0))
    deps.bundles.seed(bundle_row("DRAFT"))
    _refused(deps, sent)


def test_refused_without_artifact_host_sends_nothing(deps, sent):
    deps.artifact_host = ""
    deps.bundles.seed(bundle_row("DRAFT"))
    _refused(deps, sent)


def test_lost_conditional_write_sends_nothing(deps, sent):
    deps.bundles.seed(bundle_row("DRAFT"))
    deps.bundles.force_condition_failure = True
    _refused(deps, sent)
    assert deps.bundles.item(bundleId=BID, version=VER)["status"] == "DRAFT"


def test_concurrent_publish_race_sends_one_event(deps, sent):
    """Two publishes read DRAFT; the second's conditional write loses, so only the first sends."""
    deps.bundles.seed(bundle_row("DRAFT"))
    t.publish_rc(deps, RELEASE_A, BID, VER, "QA")
    deps.bundles.seed(bundle_row("DRAFT"))   # the second caller's stale read
    deps.bundles.before_write = lambda tbl: tbl.seed(dict(tbl.item(bundleId=BID, version=VER), status="QA"))
    with pytest.raises(t.OtaRefused):
        t.publish_rc(deps, RELEASE_A, BID, VER, "QA")
    assert len(sent) == 1


# ── skipped / failed: the publish still succeeds ─────────────────────────────

@pytest.mark.parametrize("change,reason", [
    (lambda d: setattr(d, "release_events", None), "NO_EVENT_BUS"),
    (lambda d: setattr(d, "gate_config", dict(d.gate_config, allowedSuiteCommits=[])), "NO_SUITE_COMMIT"),
    (lambda d: setattr(d, "gate_config", {"requiredSuites": ["happy-path"]}), "NO_SUITE_COMMIT"),
    (lambda d: setattr(d, "gate_config", dict(d.gate_config, requiredSuites=[])), "NO_REQUIRED_SUITES"),
])
def test_skip_reasons_keep_the_publish(deps, sent, capsys, change, reason):
    change(deps)
    deps.bundles.seed(bundle_row("DRAFT"))
    t.publish_rc(deps, RELEASE_A, BID, VER, "QA")
    assert deps.bundles.item(bundleId=BID, version=VER)["status"] == "QA"
    assert sent == []
    assert [(ln["outcome"], ln["reason"]) for ln in _lines(capsys)] == [("skipped", reason)]


def test_model_less_row_is_refused_before_any_event(deps, sent):
    deps.bundles.seed(bundle_row("DRAFT", model=""))
    _refused(deps, sent)


@pytest.mark.parametrize("model", ["", None, 7])
def test_build_detail_without_model(deps, model):
    assert rc_events.build_detail({"bundleId": BID, "model": model}, VER, "ab" * 32, deps.gate_config) == (
        None, "NO_MODEL")


def test_put_failure_does_not_fail_the_publish(deps, capsys):
    def boom(_detail):
        raise RuntimeError("PutEvents did not accept the entry: InternalFailure")
    deps.release_events = boom
    deps.bundles.seed(bundle_row("DRAFT"))
    t.publish_rc(deps, RELEASE_A, BID, VER, "QA")
    assert deps.bundles.item(bundleId=BID, version=VER)["status"] == "QA"
    lines = _lines(capsys)
    assert [ln["outcome"] for ln in lines] == ["failed"] and lines[0]["error"] == "RuntimeError"


# ── the route ────────────────────────────────────────────────────────────────

@pytest.fixture
def wired(monkeypatch, deps):
    monkeypatch.setattr(api, "_deps", deps)
    return deps


def _publish_route(channel: str) -> dict:
    method, resource = PUBLISH
    return api.handler(api_event(method, resource, RELEASE_A, path_params={"bundleId": BID, "version": VER},
                                 body={"channel": channel}), None)


def test_route_qa_publish_sends_one_event(wired, sent):
    wired.bundles.seed(bundle_row("DRAFT"))
    resp = _publish_route("QA")
    assert resp["statusCode"] == 200, resp
    assert len(sent) == 1


def test_route_refused_publish_sends_nothing(wired, sent):
    wired.bundles.seed(bundle_row("QA"))
    resp = _publish_route("QA")
    assert resp["statusCode"] == 409, resp
    assert sent == []


# ── EventBridge putter and production wiring ─────────────────────────────────

class _Events:
    def __init__(self, resp: dict):
        self.calls: list[dict] = []
        self._resp = resp

    def put_events(self, **kw):
        self.calls.append(kw)
        return self._resp


def test_putter_sends_one_entry_on_the_named_bus():
    ev = _Events({"FailedEntryCount": 0, "Entries": [{"EventId": "e-1"}]})
    rc_events.eventbridge_putter(ev, "cms-staging-ota-events")({"bundleId": BID})
    assert ev.calls == [{"Entries": [{"Source": "cms.ota", "DetailType": "ReleaseCandidatePublished",
                                      "EventBusName": "cms-staging-ota-events",
                                      "Detail": json.dumps({"bundleId": BID})}]}]


@pytest.mark.parametrize("resp", [
    {"FailedEntryCount": 1, "Entries": [{"ErrorCode": "AccessDeniedException"}]},
    {"FailedEntryCount": 0, "Entries": [{}]},
    {},
])
def test_putter_raises_when_the_entry_is_not_accepted(resp):
    with pytest.raises(RuntimeError):
        rc_events.eventbridge_putter(_Events(resp), "cms-staging-ota-events")({"bundleId": BID})


def test_putter_needs_a_bus_name():
    with pytest.raises(ValueError):
        rc_events.eventbridge_putter(_Events({}), "")


def _production_deps(monkeypatch, bus: str | None):
    """``_production_deps`` with boto3 and MSK replaced; returns (deps, the recorded events clients)."""
    import sys  # noqa: PLC0415
    import types  # noqa: PLC0415

    class Anything:
        def __getattr__(self, name):
            return lambda *a, **k: Anything()

    events_clients: list[_Events] = []

    def client(name, **kw):
        if name == "events":
            events_clients.append(_Events({"FailedEntryCount": 0, "Entries": [{"EventId": "e-1"}]}))
            return events_clients[-1]
        return Anything()

    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=client, resource=lambda *a, **k: Anything()))
    from services.ota import control_publisher  # noqa: PLC0415
    monkeypatch.setattr(control_publisher, "MskPublisher", lambda *a, **k: Anything())
    for name in ("OTA_CATALOG_TABLE", "OTA_BUNDLES_TABLE", "OTA_CAMPAIGNS_TABLE", "OTA_VEHICLE_STATUS_TABLE",
                 "OTA_ARTIFACT_BUCKET", "OTA_ASSIGNMENTS_BUCKET", "OTA_RUNNER_CLIENT_ID", "OTA_BENCH_THING_GROUP",
                 "OTA_CONTROL_TOPIC", "OTA_MSK_BOOTSTRAP", "OTA_VEHICLES_TABLE", "OTA_RECALL_INDEX_BUCKET",
                 "OTA_RECALL_INDEX_KEY", "OTA_RECALL_INDEX_REGION"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("OTA_GATE_CONFIG", "{}")
    monkeypatch.setenv("OTA_SIGNING_KEY_ID", "arn:aws:kms:us-west-2:123456789012:key/1111aaaa-2222-bbbb-3333-cccc4444dddd")
    monkeypatch.setenv("OTA_AUTHORIZATION_KEY_ID",
                       "arn:aws:kms:us-west-2:123456789012:key/5555eeee-6666-ffff-7777-0000aaaabbbb")
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    if bus is None:
        monkeypatch.delenv("OTA_EVENT_BUS_NAME", raising=False)
    else:
        monkeypatch.setenv("OTA_EVENT_BUS_NAME", bus)
    return api._production_deps(), events_clients


def test_production_deps_send_to_the_configured_bus(monkeypatch):
    deps, clients = _production_deps(monkeypatch, "cms-staging-ota-events")
    deps.release_events({"bundleId": BID})
    assert [e["EventBusName"] for c in clients for call in c.calls for e in call["Entries"]] == [
        "cms-staging-ota-events"]


@pytest.mark.parametrize("bus", [None, ""])
def test_production_deps_without_the_bus_send_nothing(monkeypatch, bus):
    """Optional like OTA_USER_CLIENT_ID: a code-only push ahead of the stack keeps every route working."""
    deps, clients = _production_deps(monkeypatch, bus)
    assert deps.release_events is None and clients == []
