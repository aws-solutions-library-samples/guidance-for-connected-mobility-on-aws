"""Guard: the FWE telemetry rule's S3 backup key is unique per upload, and its readers still parse it.

Issue issues/2026-12-07-telemetry-upload-key-collision-same-event-time/: the key was
``.../<vin>-${timestamp()}.json``. ``timestamp()`` is the IoT Core receive time in epoch ms, and
two campaigns triggered by one CAN frame usually arrive in the same millisecond, so the second
upload's object replaced the first. The key now ends ``.${sha256(encode(*, 'base64'))}.json``:
the SHA-256 of the object's own ``data`` field.

These tests render the synthesized key template for sample messages with a small renderer that
knows only the expressions this key uses, and fails on any other, so a change to the template has
to be thought through here. The renderer is not AWS IoT: plan step 0 of the issue's deploy plan
checks the same properties against a scratch rule on staging.

AWS docs: S3 action ``key`` supports substitution templates; a template can use any SQL
function, evaluated against the original payload.
  https://docs.aws.amazon.com/iot/latest/developerguide/s3-rule-action.html
  https://docs.aws.amazon.com/iot/latest/developerguide/iot-substitution-templates.html
  https://docs.aws.amazon.com/iot/latest/developerguide/iot-sql-functions.html (sha256, encode)

Run:
  deployment/.venv/bin/python -m pytest deployment/stacks/tests/test_fwe_telemetry_rule_s3_key.py -v
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

aws_cdk = pytest.importorskip("aws_cdk")
from aws_cdk import App, Environment  # noqa: E402
from aws_cdk.assertions import Template  # noqa: E402

from stacks.fwe_telemetry_stack import FweTelemetryStack  # noqa: E402

VIN = "MRDN0000000000002"
TS = 1796616299486  # 2026-12-07T04:04:59.486Z, the D4 collision in the report


@pytest.fixture(scope="module")
def s3_key_template() -> str:
    app = App()
    stack = FweTelemetryStack(
        app, "cms-test-fwe-telemetry",
        env=Environment(account="123456789012", region="us-west-2"),
    )
    rules = Template.from_stack(stack).find_resources("AWS::IoT::TopicRule")
    matches = [r for r in rules.values()
               if "cms/fleetwise/vehicles/+/signals" in r["Properties"]["TopicRulePayload"]["Sql"]]
    assert len(matches) == 1, f"expected exactly one FWE telemetry rule, found {len(matches)}"
    s3 = [a["S3"] for a in matches[0]["Properties"]["TopicRulePayload"]["Actions"] if "S3" in a]
    assert len(s3) == 1, "FWE telemetry rule must keep exactly one S3 backup action"
    key = s3[0]["Key"]
    assert isinstance(key, str), f"S3 key must be a literal template, got {key!r}"
    return key


def _render(template: str, vin: str, ts_ms: int, payload: bytes) -> str:
    """Render the key as the rule would for one message on cms/fleetwise/vehicles/<vin>/signals."""
    when = dt.datetime.fromtimestamp(ts_ms / 1000, dt.timezone.utc)  # parse_time defaults to UTC
    known = {
        "topic(4)": vin,
        "timestamp()": str(ts_ms),
        'parse_time("yyyy", timestamp())': f"{when:%Y}",
        'parse_time("MM", timestamp())': f"{when:%m}",
        'parse_time("dd", timestamp())': f"{when:%d}",
        'parse_time("HH", timestamp())': f"{when:%H}",
        "sha256(encode(*, 'base64'))": hashlib.sha256(base64.b64encode(payload)).hexdigest(),
    }

    def sub(m: re.Match) -> str:
        expr = m.group(1)
        if expr not in known:
            raise AssertionError(f"key template uses an expression this test does not model: ${{{expr}}}")
        return known[expr]

    return re.sub(r"\$\{([^}]*)\}", sub, template)  # no expression here contains "}"


def _object_body(vin: str, ts_ms: int, payload: bytes) -> dict:
    """What the S3 action writes: the SELECT's output."""
    return {"data": base64.b64encode(payload).decode("ascii"), "vehicleId": vin, "ts": ts_ms}


def test_two_uploads_received_in_the_same_ms_get_different_keys(s3_key_template):
    # Two campaigns' protos differ (campaign sync id, samples); one CAN frame, one receive ms.
    math = b"\x0a\x1fcms-fleet-telemetry-fwe-2a-math\x10\x01"
    mret = b"\x0a\x1fcms-fleet-telemetry-fwe-2a-mret\x10\x02"
    k1 = _render(s3_key_template, VIN, TS, math)
    k2 = _render(s3_key_template, VIN, TS, mret)
    assert k1 != k2, f"same key for two uploads in one ms: {k1}"


def test_the_key_is_deterministic_for_one_upload(s3_key_template):
    # Any deterministic template passes this, the pre-fix one too; with the test above it says the suffix comes
    # from the upload, not from a random id.
    payload = b"\x0a\x03abc"
    assert _render(s3_key_template, VIN, TS, payload) == _render(s3_key_template, VIN, TS, payload)


def test_key_suffix_is_the_sha256_of_the_objects_data_field(s3_key_template):
    # Checks where the suffix sits and which expression makes it; that AWS IoT evaluates it to this value is
    # live_check.py iot-proof (deploy plan step 0).
    payload = b"\x0a\x1fcms-fleet-telemetry-fwe-2a-math\x10\x01"
    key = _render(s3_key_template, VIN, TS, payload)
    body = _object_body(VIN, TS, payload)
    suffix = key.rsplit("/", 1)[1].split(".")[1]
    assert suffix == hashlib.sha256(body["data"].encode("ascii")).hexdigest()


def test_existing_readers_still_parse_the_key(s3_key_template):
    payload = b"\x0a\x03abc"
    key = _render(s3_key_template, VIN, TS, payload)
    when = dt.datetime.fromtimestamp(TS / 1000, dt.timezone.utc)
    # Every live check lists by this prefix (every-sample-stored f1-f3, 2a live_check_2a.py).
    prefix = f"fw-raw-telemetry/year={when:%Y}/month={when:%m}/day={when:%d}/hour={when:%H}/{VIN}-"
    assert key.startswith(prefix), key
    # 2a live_check_2a.py backup_objects(): receive ms from the key.
    assert int(key.rsplit("-", 1)[-1].split(".", 1)[0]) == TS
    # every-sample-stored f1_check.py: VIN fallback from the file name.
    assert key.rsplit("/", 1)[1].split("-")[0] == VIN
    assert key.endswith(".json")


def test_new_keys_sort_by_receive_time(s3_key_template):
    # f3_late_upload.py takes sorted(keys)[-1] as the car's newest upload this hour.
    k_early = _render(s3_key_template, VIN, TS, b"\xff" * 8)
    k_late = _render(s3_key_template, VIN, TS + 1, b"\x00" * 8)
    assert sorted([k_late, k_early]) == [k_early, k_late]


def test_hive_partitions_are_real_dates(s3_key_template):
    key = _render(s3_key_template, VIN, TS, b"x")
    assert "/year=2026/month=12/day=07/hour=04/" in key, key


def test_renderer_refuses_an_expression_it_does_not_model():
    with pytest.raises(AssertionError, match="does not model"):
        _render("${newuuid()}.json", VIN, TS, b"x")


def test_object_body_shape_matches_the_rule_sql():
    # The renderer's notion of the object's data field must match the SELECT this rule runs.
    app = App()
    stack = FweTelemetryStack(app, "cms-test-fwe-telemetry-sql",
                              env=Environment(account="123456789012", region="us-west-2"))
    rules = Template.from_stack(stack).find_resources("AWS::IoT::TopicRule")
    sql = next(r["Properties"]["TopicRulePayload"]["Sql"] for r in rules.values()
               if "cms/fleetwise/vehicles/+/signals" in r["Properties"]["TopicRulePayload"]["Sql"])
    assert sql.startswith("SELECT encode(*, 'base64') AS data, topic(4) AS vehicleId, timestamp() AS ts "), sql
    aliases = re.findall(r"\bAS\s+(\w+)", sql.split(" FROM ")[0])
    assert sorted(_object_body(VIN, TS, b"x")) == sorted(aliases), (aliases, sql)
