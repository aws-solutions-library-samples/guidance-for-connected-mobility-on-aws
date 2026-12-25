"""Guards for the telemetry backup bucket and the MQTT Direct rule's S3 key.

Spec 2026-12-19-cost-defects-f1-f2, F2:

1. The bucket ``cms-<stage>-telemetry-backup-<region>-<account>`` had no lifecycle rule. One
   ~1 KB object per message accrued without end (1.07M objects on staging, 2026-12-14). The two
   raw-telemetry prefixes now expire after TELEMETRY_BACKUP_RETENTION_DAYS; ``table-exports/``
   (archived DynamoDB tables) must not.
2. The MQTT Direct rule ``cms_<stage>_iot_msk_rule`` built its key with ``${timestamp("yyyy")}``.
   AWS IoT SQL ``timestamp()`` takes no format and returns epoch ms, so every message made its
   own ``year=<ms>/month=<ms>/...`` partition. ``parse_time(fmt, timestamp())`` formats; the FWE
   rule was fixed the same way (issues/2026-09-01-fwe-telemetry-s3-action-iac-drift/).

The key test renders the synthesized template with a renderer that knows only the expressions
this key uses and fails on any other (as test_fwe_telemetry_rule_s3_key.py does).
AWS docs: https://docs.aws.amazon.com/iot/latest/developerguide/iot-sql-functions.html
(timestamp, parse_time); https://docs.aws.amazon.com/iot/latest/developerguide/s3-rule-action.html

Mutation targets (each fails its own assertion):
  1. Key back to ${timestamp("yyyy")}          -> synth refuses (guard) and test_key_partitions_are_real_dates
  2. Lifecycle rule removed                    -> test_both_raw_prefixes_expire
  3. Rule widened to the whole bucket (no prefix)
                                               -> test_table_exports_never_expire
  4. Tiering added instead of / with expiry    -> test_expiry_not_tiering
  5. S3 action dropped from the rule           -> synth refuses (guard)

Run (from deployment/):
    ../.venv/bin/python -m pytest stacks/tests/test_telemetry_backup_bucket.py -q
"""
from __future__ import annotations

import datetime as dt
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

aws_cdk = pytest.importorskip("aws_cdk")
from aws_cdk import App, Environment  # noqa: E402
from aws_cdk.assertions import Template  # noqa: E402

from stacks.telemetry_integration_stack import (  # noqa: E402
    TELEMETRY_BACKUP_RETENTION_DAYS,
    TelemetryIntegrationStack,
)

_STAGE = "staging"
_STACK = f"cms-{_STAGE}-telemetry-integration"
_BUCKET = f"cms-{_STAGE}-telemetry-backup-us-west-2-123456789012"
CLIENT = "MRDN0000000000002"
TS = 1796616299486  # 2026-12-07T04:04:59.486Z


@pytest.fixture(scope="module")
def template() -> Template:
    app = App()
    stack = TelemetryIntegrationStack(
        app, _STACK, env=Environment(account="123456789012", region="us-west-2"))
    return Template.from_stack(stack)


def _bucket(template: Template) -> dict:
    found = [r["Properties"] for r in template.find_resources("AWS::S3::Bucket").values()
             if r["Properties"].get("BucketName") == _BUCKET]
    assert len(found) == 1, f"expected the backup bucket {_BUCKET}"
    return found[0]


def _rules(template: Template) -> list[dict]:
    return _bucket(template).get("LifecycleConfiguration", {}).get("Rules", [])


def _msk_rule_s3_key(template: Template) -> str:
    rules = [r for r in template.find_resources("AWS::IoT::TopicRule").values()
             if r["Properties"].get("RuleName") == f"cms_{_STAGE}_iot_msk_rule"]
    assert len(rules) == 1
    s3 = [a["S3"] for a in rules[0]["Properties"]["TopicRulePayload"]["Actions"] if "S3" in a]
    assert len(s3) == 1, "the MQTT Direct rule keeps exactly one S3 backup action"
    assert s3[0]["BucketName"] == _BUCKET
    key = s3[0]["Key"]
    assert isinstance(key, str), key
    return key


def _render(key: str, client_id: str, ts_ms: int) -> str:
    when = dt.datetime.fromtimestamp(ts_ms / 1000, dt.timezone.utc)  # parse_time defaults to UTC
    known = {
        "clientId()": client_id,
        "timestamp()": str(ts_ms),
        'parse_time("yyyy", timestamp())': f"{when:%Y}",
        'parse_time("MM", timestamp())': f"{when:%m}",
        'parse_time("dd", timestamp())': f"{when:%d}",
        'parse_time("HH", timestamp())': f"{when:%H}",
    }

    def sub(m: re.Match) -> str:
        if m.group(1) not in known:
            raise AssertionError(f"key uses an expression this test does not model: ${{{m.group(1)}}}")
        return known[m.group(1)]

    return re.sub(r"\$\{([^}]*)\}", sub, key)


# ── key ────────────────────────────────────────────────────────────────────────

def test_key_partitions_are_real_dates(template):
    key = _render(_msk_rule_s3_key(template), CLIENT, TS)
    assert key == f"raw-telemetry/year=2026/month=12/day=07/hour=04/{CLIENT}-{TS}.json", key


def test_key_has_no_formatless_timestamp(template):
    assert not re.search(r'timestamp\(\s*"', _msk_rule_s3_key(template))


def test_two_hours_land_in_two_partitions(template):
    tpl = _msk_rule_s3_key(template)
    a, b = _render(tpl, CLIENT, TS), _render(tpl, CLIENT, TS + 3_600_000)
    assert a.split("/")[4] == "hour=04" and b.split("/")[4] == "hour=05", (a, b)


# ── lifecycle ──────────────────────────────────────────────────────────────────

def test_retention_is_90_days():
    assert TELEMETRY_BACKUP_RETENTION_DAYS == 90


def test_both_raw_prefixes_expire(template):
    by_prefix = {r.get("Prefix"): r for r in _rules(template)}
    for prefix in ("raw-telemetry/", "fw-raw-telemetry/"):
        rule = by_prefix.get(prefix)
        assert rule is not None, f"no lifecycle rule for {prefix}: {list(by_prefix)}"
        assert rule["Status"] == "Enabled"
        assert rule["ExpirationInDays"] == TELEMETRY_BACKUP_RETENTION_DAYS
        assert rule["AbortIncompleteMultipartUpload"] == {"DaysAfterInitiation": 1}


def test_table_exports_never_expire(template):
    # Every rule is scoped to a raw-telemetry prefix; none can reach table-exports/.
    rules = _rules(template)
    assert rules
    for rule in rules:
        prefix = rule.get("Prefix") or ""
        assert prefix in ("raw-telemetry/", "fw-raw-telemetry/"), rule
        assert "Filter" not in rule, rule


def test_expiry_not_tiering(template):
    # 1 KB objects: Standard-IA / Glacier bill a 128 KB minimum per object plus a
    # transition charge per object, so tiering costs more than Standard.
    for rule in _rules(template):
        assert "Transitions" not in rule and "Transition" not in rule, rule
