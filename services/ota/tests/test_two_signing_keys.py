# SPDX-License-Identifier: Apache-2.0
"""C1.2 two keys (issue SDV 2026-12-14-ota-one-key-manifests-and-authorizations): manifests and software headers are
signed with the release key (``deps.signer``), wave authorizations with the wave-authorization key
(``deps.authorization_signer``). The car refuses a configuration where the two are one key (SDV R8 check), so the
cloud refuses it too: one signer object for both, or both env settings naming the same KMS key."""
from __future__ import annotations

import pytest

from services.ota import api
from services.ota import signing as s
from services.ota import transitions as t
from services.ota.tests.fakes import OPERATOR_A, OPERATOR_B, RELEASE_A, RELEASE_B, bundle_row, campaign_row
from services.ota.tests.test_signing import W1_VINS, W2_VINS, _running

BID, VER = "meridian-m1", "5.0.0-rc"
KEY_A = "arn:aws:kms:us-west-2:123456789012:key/1111aaaa-2222-bbbb-3333-cccc4444dddd"
KEY_B = "arn:aws:kms:us-west-2:123456789012:key/5555eeee-6666-ffff-7777-0000aaaabbbb"


# ── which key signs what ────────────────────────────────────────────────────

@pytest.mark.parametrize("kind", sorted(s.AUTHORIZATION_KINDS))
def test_authorization_kinds_sign_with_the_authorization_key(deps, kind):
    s.sign_logged(deps, b"m", kind, "1", "a")
    assert deps.authorization_signer.messages == [b"m"] and deps.signer.messages == []


@pytest.mark.parametrize("kind", sorted(s.RELEASE_KINDS))
def test_release_kinds_sign_with_the_release_key(deps, kind):
    s.sign_logged(deps, b"m", kind, "DEV#manifest", "a")
    assert deps.signer.messages == [b"m"] and deps.authorization_signer.messages == []


def test_every_sign_log_kind_has_exactly_one_key():
    assert s.AUTHORIZATION_KINDS.isdisjoint(s.RELEASE_KINDS)
    assert s.AUTHORIZATION_KINDS | s.RELEASE_KINDS == s.SIGN_LOG_KINDS


def test_start_approval_signs_wave_1_with_the_authorization_key_only(deps):
    deps.campaigns.seed(campaign_row("CREATED"))
    deps.assignments.append("camp-1", 1, list(W1_VINS))
    deps.assignments.append("camp-1", 2, list(W2_VINS))
    t.request_start(deps, OPERATOR_A, "camp-1")
    t.approve_start(deps, OPERATOR_B, "camp-1")
    assert len(deps.authorization_signer.messages) == 1 and deps.signer.messages == []


def test_wave_ready_signs_with_the_authorization_key_only(deps):
    _running(deps)
    s.on_wave_ready(deps, {"type": "WaveReady", "campaignId": "camp-1", "wave": 2})
    assert len(deps.authorization_signer.messages) == 1 and deps.signer.messages == []


@pytest.mark.parametrize("channel", ["DEV", "QA"])
def test_channel_publish_signs_with_the_release_key_only(deps, channel):
    deps.bundles.seed(bundle_row("DRAFT"))
    t.publish_rc(deps, RELEASE_A, BID, VER, channel)
    assert deps.signer.messages and deps.authorization_signer.messages == []


def test_promotion_signs_with_the_release_key_only(deps):
    deps.bundles.seed(bundle_row("QA"))
    t.request_promotion(deps, RELEASE_A, BID, VER)
    t.approve_promotion(deps, RELEASE_B, BID, VER)
    assert deps.signer.messages and deps.authorization_signer.messages == []


# ── one key for both is refused ─────────────────────────────────────────────

@pytest.mark.parametrize("kind", ["start", "channelPublish"])
def test_one_signer_object_for_both_is_refused_before_signing(deps, kind):
    deps.authorization_signer = deps.signer
    with pytest.raises(s.SigningRefused) as e:
        s.sign_logged(deps, b"m", kind, "1", "a")
    assert e.value.code == "ONE_KEY_FOR_BOTH" and deps.signer.messages == []


def test_wave_ready_with_one_signer_for_both_signs_nothing(deps):
    _running(deps)
    deps.authorization_signer = deps.signer
    with pytest.raises(s.SigningRefused):
        s.on_wave_ready(deps, {"type": "WaveReady", "campaignId": "camp-1", "wave": 2})
    assert deps.signer.messages == [] and deps.control.records == []


def test_missing_authorization_signer_refuses_a_wave_and_not_a_release(deps):
    deps.authorization_signer = None
    with pytest.raises(s.SigningRefused) as e:
        s.sign_logged(deps, b"m", "start", "1", "a")
    assert e.value.code == "NO_AUTHORIZATION_KEY" and deps.signer.messages == []
    s.sign_logged(deps, b"r", "channelPublish", "DEV#manifest")
    assert deps.signer.messages == [b"r"]


@pytest.mark.parametrize("a, b, same", [
    (KEY_A, KEY_A, True),
    (KEY_A, "1111aaaa-2222-bbbb-3333-cccc4444dddd", True),
    (KEY_A, "1111AAAA-2222-BBBB-3333-CCCC4444DDDD", True),
    (KEY_A, KEY_B, False),
    ("1111aaaa-2222-bbbb-3333-cccc4444dddd", "5555eeee-6666-ffff-7777-0000aaaabbbb", False)])
def test_same_kms_key(a, b, same):
    assert api.same_kms_key(a, b) is same


def _full_env(monkeypatch, signing: str, authorization: str) -> None:
    for name in ("OTA_CATALOG_TABLE", "OTA_BUNDLES_TABLE", "OTA_CAMPAIGNS_TABLE", "OTA_VEHICLE_STATUS_TABLE",
                 "OTA_ARTIFACT_BUCKET", "OTA_ASSIGNMENTS_BUCKET", "OTA_RUNNER_CLIENT_ID", "OTA_BENCH_THING_GROUP",
                 "OTA_CONTROL_TOPIC", "OTA_MSK_BOOTSTRAP", "OTA_VEHICLES_TABLE", "OTA_RECALL_INDEX_BUCKET",
                 "OTA_RECALL_INDEX_KEY", "OTA_RECALL_INDEX_REGION"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("OTA_GATE_CONFIG", "{}")
    monkeypatch.setenv("OTA_SIGNING_KEY_ID", signing)
    monkeypatch.setenv("OTA_AUTHORIZATION_KEY_ID", authorization)


def test_production_deps_refuse_one_key_for_both(monkeypatch):
    _full_env(monkeypatch, KEY_A, KEY_A)
    with pytest.raises(RuntimeError, match="name the same key"):
        api._production_deps()


@pytest.mark.parametrize("setting", ["OTA_SIGNING_KEY_ID", "OTA_AUTHORIZATION_KEY_ID"])
@pytest.mark.parametrize("value", ["1111aaaa-2222-bbbb-3333-cccc4444dddd",
                                   "arn:aws:kms:us-west-2:123456789012:alias/ota-release", "alias/ota-release",
                                   KEY_A + "/x", KEY_A + ":alias/y", "x" + KEY_A])
def test_production_deps_require_key_arns(monkeypatch, setting, value):
    """An alias or a bare ID could name the other key without same_kms_key seeing it (security p261 c1 S2)."""
    _full_env(monkeypatch, KEY_A, KEY_B)
    monkeypatch.setenv(setting, value)
    with pytest.raises(RuntimeError, match=f"{setting} must be a KMS key ARN"):
        api._production_deps()


def test_production_signers_use_their_own_keys(monkeypatch):
    """Security p261 c1 S1: ``signer`` signs with OTA_SIGNING_KEY_ID, ``authorization_signer`` with
    OTA_AUTHORIZATION_KEY_ID (a swapped wiring would pass every fake-signer test)."""
    import sys  # noqa: PLC0415
    import types  # noqa: PLC0415

    calls = []

    class Kms:
        def sign(self, **kw):
            calls.append(kw)
            return {"Signature": b"der"}

    class Anything:
        def __getattr__(self, name):
            return lambda *a, **k: Anything()

    fake_boto3 = types.SimpleNamespace(client=lambda name, **kw: Kms() if name == "kms" else Anything(),
                                       resource=lambda name, **kw: Anything())
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)
    from services.ota import control_publisher  # noqa: PLC0415
    monkeypatch.setattr(control_publisher, "MskPublisher", lambda *a, **k: Anything())
    _full_env(monkeypatch, KEY_A, KEY_B)
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    deps = api._production_deps()
    deps.signer.sign(b"manifest")
    deps.authorization_signer.sign(b"authorization")
    assert [c["KeyId"] for c in calls] == [KEY_A, KEY_B]
    assert deps.signer is not deps.authorization_signer


def test_production_deps_require_the_authorization_key(monkeypatch):
    _full_env(monkeypatch, KEY_A, "")
    with pytest.raises(RuntimeError, match="OTA_AUTHORIZATION_KEY_ID"):
        api._production_deps()


def _production_deps_offline(monkeypatch):
    import sys  # noqa: PLC0415
    import types  # noqa: PLC0415

    class Anything:
        def __getattr__(self, name):
            return lambda *a, **k: Anything()

    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=lambda *a, **k: Anything(),
                                                                    resource=lambda *a, **k: Anything()))
    from services.ota import control_publisher  # noqa: PLC0415
    monkeypatch.setattr(control_publisher, "MskPublisher", lambda *a, **k: Anything())
    _full_env(monkeypatch, KEY_A, KEY_B)
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    return api._production_deps()


@pytest.mark.parametrize("value, on", [("true", True), ("false", False), ("True", False), ("", False), (None, False)])
def test_production_deps_read_the_self_approval_setting(monkeypatch, value, on):
    """D34: the deployed deps carry OTA_ADMIN_SELF_APPROVAL from the Lambda environment (prompt 275: it was read
    from the required-config dict, which doesn't list it, so self-approval was always off on staging)."""
    if value is None:
        monkeypatch.delenv("OTA_ADMIN_SELF_APPROVAL", raising=False)
    else:
        monkeypatch.setenv("OTA_ADMIN_SELF_APPROVAL", value)
    assert _production_deps_offline(monkeypatch).admin_self_approval is on
