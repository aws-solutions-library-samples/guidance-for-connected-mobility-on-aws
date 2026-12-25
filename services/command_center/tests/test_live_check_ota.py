"""``live_check.check_ota`` against fakes (T5.1): the OTA parity rule itself, not the stage."""
from __future__ import annotations

import pytest

import live_check as lc


class _Ddb:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def scan(self, **kw):
        self.calls.append(kw)
        i = int((kw.get("ExclusiveStartKey") or {}).get("i", 0))
        out = {"Items": self.pages[i]}
        if i + 1 < len(self.pages):
            out["LastEvaluatedKey"] = {"i": i + 1}
        return out


class _Boto:
    def __init__(self, ddb):
        self.ddb = ddb

    def client(self, name, region_name=None):
        assert name == "dynamodb"
        return self.ddb


class _Api:
    def __init__(self, items=None, status=200):
        self.cfg = {"otaApiEndpoint": "https://example.invalid/api/v1/ota"}
        self.items, self.status = items, status

    def get(self, user, url, route=None):
        assert route == "ota_campaigns" and url.endswith("/campaigns")
        return self.status, {"items": self.items or []}, 0.0


def _row(status, sil=None):
    r = {"campaignId": {"S": "c"}, "status": {"S": status}}
    if sil is not None:
        r["silRun"] = {"BOOL": sil}
    return r


def _body(headline, halted, state="ok"):
    return {"tiles": [{"id": "ota", "state": state, "headline": {"value": headline},
                       "supporting": [{"label": "Halted waves", "value": halted},
                                      {"label": "Stalled cars", "value": 0}]}]}


ENV = {"OTA_CAMPAIGNS_TABLE": "t"}


def test_equal_counts_pass_and_every_page_is_read():
    ddb = _Ddb([[_row("RUNNING"), _row("CANCELLED")], [_row("HALTED"), _row("RUNNING", sil=True)]])
    api = _Api([{"status": "RUNNING"}, {"status": "HALTED"}, {"status": "RUNNING", "silRun": True}])
    out = lc.check_ota(api, _body(2, 1), _Boto(ddb), ENV)
    assert out["status"] == lc.PASS and out["table_active"] == 2 and out["screen_active"] == 2
    assert len(ddb.calls) == 2


def test_tile_off_by_one_fails():
    ddb = _Ddb([[_row("RUNNING"), _row("HALTED")]])
    assert lc.check_ota(_Api([{"status": "RUNNING"}, {"status": "HALTED"}]), _body(3, 1), _Boto(ddb),
                        ENV)["status"] == lc.FAIL
    assert lc.check_ota(_Api([{"status": "RUNNING"}, {"status": "HALTED"}]), _body(2, 0), _Boto(ddb),
                        ENV)["status"] == lc.FAIL


def test_screen_disagreeing_with_table_fails_and_a_refused_screen_is_not_judged():
    ddb = _Ddb([[_row("RUNNING")]])
    assert lc.check_ota(_Api([]), _body(1, 0), _Boto(ddb), ENV)["status"] == lc.FAIL
    out = lc.check_ota(_Api(status=403), _body(1, 0), _Boto(ddb), ENV)
    assert out["status"] == lc.PASS and out["screen_active"] is None and out["screen_http_status"] == 403


def test_nothing_anywhere_is_skipped_not_passed():
    out = lc.check_ota(_Api([]), _body(0, 0), _Boto(_Ddb([[]])), ENV)
    assert out["status"] == lc.SKIPPED and out["reason"] == "no OTA campaigns on staging"


def test_not_connected_after_the_deploy_fails():
    assert lc.check_ota(_Api([]), _body(None, None, state="not_connected"), _Boto(_Ddb([[]])),
                        ENV)["status"] == lc.FAIL


class _Iam:
    """Allows exactly the provider projections with SPECIFIC_ATTRIBUTES (what the role grants)."""

    def __init__(self, allow_all=False, require_select=False, widen=None, drop_null=None):
        # require_select: the grant uses StringEquals (not IfExists) on Select. widen: (action, arn, attr) added.
        self.allow_all, self.calls, self.contexts = allow_all, [], []
        self.require_select, self.widen, self.drop_null = require_select, widen, drop_null  # drop_null: (action, arn)

    def simulate_principal_policy(self, *, PolicySourceArn, ActionNames, ResourceArns, ContextEntries=()):
        from providers import ota
        self.calls.append((ActionNames[0], ResourceArns[0]))
        ctx = {e["ContextKeyName"]: e["ContextKeyValues"] for e in ContextEntries}
        attrs = ctx.get("dynamodb:Attributes")
        select = (ctx.get("dynamodb:Select") or [None])[0]
        self.contexts.append((ActionNames[0], ResourceArns[0], ctx))
        grants = {("dynamodb:BatchGetItem", "arn:t"): ota.CAMPAIGN_ROW_ATTRIBUTES,
                  ("dynamodb:Query", "arn:t/index/status-index"): ota.CAMPAIGN_INDEX_ATTRIBUTES,
                  ("dynamodb:Query", "arn:s/index/campaignId-index"): ota.STATUS_ROW_ATTRIBUTES}
        allowed = grants.get((ActionNames[0], ResourceArns[0]))
        if allowed is not None and self.widen and self.widen[:2] == (ActionNames[0], ResourceArns[0]):
            allowed = (*allowed, self.widen[2])
        # As the grant: Null(Attributes)=false, ForAllValues on Attributes, StringEqualsIfExists on Select.
        null_ok = attrs is not None or self.drop_null == (ActionNames[0], ResourceArns[0])
        ok = self.allow_all or (allowed is not None and null_ok and set(attrs or ()) <= set(allowed)
                                and select in ((("SPECIFIC_ATTRIBUTES",) if self.require_select
                                                else (None, "SPECIFIC_ATTRIBUTES"))))
        return {"EvaluationResults": [{"EvalDecision": "allowed" if ok else "implicitDeny"}]}


class _IamBoto:
    def __init__(self, iam):
        self.iam = iam

    def client(self, name, region_name=None):
        if name == "iam":
            return self.iam

        class _D:
            def describe_table(self, *, TableName):
                return {"Table": {"TableArn": {"t-c": "arn:t", "t-s": "arn:s"}[TableName]}}
        return _D()


IAM_ENV = {"OTA_CAMPAIGNS_TABLE": "t-c", "OTA_VEHICLE_STATUS_TABLE": "t-s"}


def test_iam_probes_cover_all_three_reads_and_pass_on_the_granted_shape():
    iam = _Iam()
    allowed, denied = lc.check_iam_ota(_IamBoto(iam), "role", IAM_ENV)
    assert allowed["status"] == lc.PASS and denied["status"] == lc.PASS, (allowed, denied)
    assert {a for a, _ in iam.calls} == {"dynamodb:BatchGetItem", "dynamodb:Query"}
    assert {r for _, r in iam.calls} == {"arn:t", "arn:t/index/status-index", "arn:s/index/campaignId-index"}
    # BatchGetItem probes never carry Select, as a real request doesn't; the no-projection one carries neither
    # key (only Null refuses it).
    batch = [c for a, r, c in iam.contexts if a == "dynamodb:BatchGetItem"]
    assert batch and all("dynamodb:Select" not in c for c in batch)
    assert {} in batch


def test_allowed_probe_fails_if_the_grant_requires_select():
    # A real BatchGetItem has no Select: a grant on StringEquals would refuse every provider read.
    allowed, _ = lc.check_iam_ota(_IamBoto(_Iam(require_select=True)), "role", IAM_ENV)
    assert allowed["status"] == lc.FAIL
    assert allowed["decisions"]["batch_projection"] == "implicitDeny"


def test_denied_probe_fails_if_the_campaign_index_grant_gains_an_attribute():
    _, denied = lc.check_iam_ota(
        _IamBoto(_Iam(widen=("dynamodb:Query", "arn:t/index/status-index", "haltHistory"))), "role", IAM_ENV)
    assert denied["status"] == lc.FAIL
    assert denied["decisions"]["campaign_index_extra_attribute"] == "allowed"


def test_iam_probes_fail_on_a_role_that_allows_everything():
    _, denied = lc.check_iam_ota(_IamBoto(_Iam(allow_all=True)), "role", IAM_ENV)
    assert denied["status"] == lc.FAIL


@pytest.mark.parametrize("statement", [("dynamodb:BatchGetItem", "arn:t"),
                                       ("dynamodb:Query", "arn:t/index/status-index"),
                                       ("dynamodb:Query", "arn:s/index/campaignId-index")])
def test_denied_probe_fails_if_any_statement_drops_null(statement):
    # Each of the three statements' Null(Attributes)=false is probed by a request carrying neither key.
    _, denied = lc.check_iam_ota(_IamBoto(_Iam(drop_null=statement)), "role", IAM_ENV)
    assert denied["status"] == lc.FAIL, denied
