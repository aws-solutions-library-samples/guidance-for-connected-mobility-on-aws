# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""No DynamoDB stream on a CMS storage table has more than two readers.

ADP spec ``2026-10-04-cms-adp-convergence-stage2`` task 3.4 (and the S5 finding
that motivated it: a spec sentence asserted a reader count and missed
``MaintenanceAlertsLatestUpdater``, which cost that spec a table). DynamoDB
Streams throttles a shard read by more than two consumers at once, so a third
Lambda event-source mapping on one stream slows every reader of it.

Readers are counted from what actually creates them, not from prose:

* CMS: every ``AWS::Lambda::EventSourceMapping`` in the synthesized storage
  stack (with ``dmsEventBusName`` set, as staging is, so the two DMS
  publishers' mappings exist) and subscriptions stack (whose vehicles mapping
  imports the storage stack's ``vehicles-stream-arn`` export);
* ADP: the optional ``cms_ingest`` transformer, one mapping per stream ARN it
  takes from context. Pinned below as :data:`_ADP_TRANSFORMER_STREAMS`; when
  ADP's source is reachable (``ADP_REPO_ROOT``, default the sibling
  ``automotive-data-platform-on-aws`` checkout) the pin is compared with the
  stream keys ADP's ``cms_ingest_source_stack.py`` reads, so a stream ADP adds
  fails here. Until ADP's stage 2 branch lands, point ``ADP_REPO_ROOT`` at it.

``test_reader_counts`` pins the exact count per stream (the 2026-10-08 baseline
plus ADP stage 2's eight streams and FI stage E's three); ``test_no_stream_over_budget`` is the rule;
``test_budget_check_refuses_a_third_reader`` proves the rule catches a third
mapping on ``safety-events`` (the stream stage 2 fills to two);
``test_budget_counts_adp_on_the_stage_e_streams`` proves ADP's reader of the
three FI stage E streams is counted (two CMS mappings on ``vehicle-moves`` → 3).

Run (from deployment/):
    ../.venv/bin/python -m pytest stacks/tests/test_stream_reader_budget.py -q
"""
from __future__ import annotations

import ast
import copy
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"  # AWS documentation placeholder
_REGION = "us-west-2"
_STORAGE = f"cms-{_STAGE}-storage"
_SUBSCRIPTIONS = f"cms-{_STAGE}-subscriptions"
_BUDGET = 2

#: Streams ADP's optional cms_ingest transformer maps, one mapping each:
#: stage 1 (vehicles, fleets, fleet-enrollment), stage D task 2.8 (pm-plans),
#: stage 2 task 3.2 (the next eight), FI stage E task 2.3 (fleet-locations,
#: vehicle-moves, vehicle-groundings; ADP ``c53a9f4e``, pinned here 2026-12-07,
#: issue ``2026-12-07-adp-stream-pin-stale``). Table-name suffixes after
#: ``cms-{stage}-storage-``.
_ADP_TRANSFORMER_STREAMS: frozenset[str] = frozenset({
    "vehicles", "fleets", "fleet-enrollment", "pm-plans",
    "trips", "safety-events", "dtc-history", "service-history",
    "charging-sessions", "drivers", "record-coverage", "telemetry",
    "fleet-locations", "vehicle-moves", "vehicle-groundings",
})

#: ADP streams with no table in this repo yet. Empty since FI stage D task 7.3
#: created the pm-plans table (``ffe3ef65b``); its ADP reader is now counted in
#: ``_EXPECTED_READERS``. ``test_not_yet_streams_are_exactly_the_missing_tables``
#: fails the day another ADP-mapped stream lacks its table, or a listed one lands.
_ADP_STREAMS_NOT_YET_IN_CMS: frozenset[str] = frozenset()

#: Readers per stream once stage 2 is deployed: CMS mappings + ADP's one.
#: The 2026-10-08 CMS-plus-ADP baseline (task 3.4) was trips 0, safety-events 1,
#: service-history 0, telemetry 0, maintenance-alerts 2, vehicles 2,
#: fleet-enrollment 2, fleets 1; stage 2 adds ADP to eight streams.
_EXPECTED_READERS: dict[str, int] = {
    "vehicles": 2,             # subscriptions listener + ADP
    "fleets": 1,               # ADP
    "fleet-enrollment": 2,     # FleetMembershipPublisher + ADP
    "pm-plans": 1,             # ADP (FI stage D task 2.8; table from task 7.3)
    "maintenance-alerts": 2,   # MaintenanceAlertsLatestUpdater + DmsAlertPublisher (full)
    "safety-events": 2,        # SafetyEventLatestUpdater + ADP (full)
    "trips": 1,
    "dtc-history": 1,
    "service-history": 1,
    "charging-sessions": 1,
    "drivers": 1,
    "record-coverage": 1,
    "telemetry": 1,
    # FI stage E: ADP's reader only (staging 2026-12-07, read only: one mapping each,
    # adp-staging-foundation-cms-ingest-transformer).
    "fleet-locations": 1,
    "vehicle-moves": 1,
    "vehicle-groundings": 1,
}


def _synth(build) -> dict:
    from aws_cdk import App, Environment

    saved = {k: os.environ.get(k) for k in ("DEPLOYMENT_STAGE", "AWS_REGION", "DMS_EVENT_BUS_NAME")}
    os.environ.update({"DEPLOYMENT_STAGE": _STAGE, "AWS_REGION": _REGION})
    os.environ.pop("DMS_EVENT_BUS_NAME", None)
    try:
        app = App(context={"dmsEventBusName": "dms-staging-events"})
        name = build(app, Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(app.synth().get_stack_by_name(name).template))
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@pytest.fixture(scope="module")
def storage() -> dict:
    from stacks.storage_stack import StorageStack  # noqa: PLC0415

    def build(app, env):
        StorageStack(app, _STORAGE, env=env)
        return _STORAGE

    return _synth(build)


@pytest.fixture(scope="module")
def subscriptions() -> dict:
    from stacks.subscriptions_stack import SubscriptionsStack  # noqa: PLC0415

    def build(app, env):
        SubscriptionsStack(app, _SUBSCRIPTIONS, stage=_STAGE, env=env)
        return _SUBSCRIPTIONS

    return _synth(build)


def _suffix(table_name: str) -> str:
    storage_prefix = f"{_STORAGE}-"
    stage_prefix = f"cms-{_STAGE}-"
    if table_name.startswith(storage_prefix):
        return table_name[len(storage_prefix):]
    # Non-storage-prefixed tables (e.g. cms-{stage}-critical-events):
    # the engine episodes table has a stream; AVX T4.3 will be its one reader
    # (budget of 2). No ADP mapping, so no entry in _ADP_TRANSFORMER_STREAMS.
    if table_name.startswith(stage_prefix):
        return table_name[len(stage_prefix):]
    pytest.fail(f"Cannot determine stream suffix for table: {table_name!r}")


def _streamed_tables(storage: dict) -> dict[str, str]:
    """logical id -> table suffix, for every storage table with a stream."""
    out = {}
    for lid, r in storage["Resources"].items():
        if r.get("Type") == "AWS::DynamoDB::Table" and r["Properties"].get("StreamSpecification"):
            out[lid] = _suffix(r["Properties"]["TableName"])
    return out


def _exports(storage: dict) -> dict[str, str]:
    """export name -> logical id of the table whose StreamArn it carries."""
    out = {}
    for o in storage.get("Outputs", {}).values():
        v, name = o.get("Value"), o.get("Export", {}).get("Name")
        if isinstance(v, dict) and v.get("Fn::GetAtt", [None, None])[1] == "StreamArn" and name:
            out[name] = v["Fn::GetAtt"][0]
    return out


#: The platform contract keys that carry a storage table's stream ARN (Design § 1). An importer reads them through an
#: ``AWS::SSM::Parameter::Value<String>`` template parameter whose Default is the key name.
_STREAM_KEYS = ("streams/vehicles", "streams/critical-events")


def _stream_keys(storage: dict) -> dict[str, str]:
    """SSM key name -> logical id of the table whose StreamArn storage writes there."""
    wanted = {f"/platform/{_STAGE}/{k}" for k in _STREAM_KEYS}
    out = {}
    for r in storage["Resources"].values():
        if r.get("Type") != "AWS::SSM::Parameter":
            continue
        name, value = r["Properties"].get("Name"), r["Properties"].get("Value")
        if name in wanted and isinstance(value, dict) and value.get("Fn::GetAtt", [None, None])[1] == "StreamArn":
            out[name] = value["Fn::GetAtt"][0]
    assert set(out) == wanted, f"storage does not write every stream key from a table StreamArn: {sorted(out)}"
    return out


def _ssm_stream_table(tpl: dict, arn: dict, stream_keys: dict[str, str]) -> str | None:
    """Table logical id for a ``Ref`` to an SSM-typed parameter whose Default is a stream key, else None."""
    ref = arn.get("Ref") if isinstance(arn, dict) else None
    param = tpl.get("Parameters", {}).get(ref) if isinstance(ref, str) else None
    if not param or param.get("Type") != "AWS::SSM::Parameter::Value<String>":
        return None
    return stream_keys.get(param.get("Default"))


def count_readers(storage: dict, others: list[dict], adp_streams) -> Counter:
    """Readers per stream suffix. Fails on a mapping whose stream it cannot name."""
    streamed = _streamed_tables(storage)
    exports = _exports(storage)
    stream_keys = _stream_keys(storage)
    counts: Counter = Counter({s: 0 for s in streamed.values()})
    for tpl in [storage, *others]:
        for lid, r in tpl["Resources"].items():
            if r.get("Type") != "AWS::Lambda::EventSourceMapping":
                continue
            arn = r["Properties"]["EventSourceArn"]
            if "Fn::GetAtt" in arn:
                table_lid = arn["Fn::GetAtt"][0]
            elif "Fn::ImportValue" in arn:
                table_lid = exports[arn["Fn::ImportValue"]]
            elif (ssm_lid := _ssm_stream_table(tpl, arn, stream_keys)) is not None:
                table_lid = ssm_lid
            else:
                raise AssertionError(f"{lid}: cannot resolve stream of {arn!r}")
            assert table_lid in streamed, f"{lid} maps a table with no stream: {table_lid}"
            counts[streamed[table_lid]] += 1
    for s in adp_streams:
        if s not in counts:
            assert s in _ADP_STREAMS_NOT_YET_IN_CMS, f"ADP maps {s}, which has no stream in this repo"
            continue
        counts[s] += 1
    return counts


def over_budget(counts: Counter) -> dict[str, int]:
    return {s: n for s, n in counts.items() if n > _BUDGET}


def test_the_three_stage2_streams_exist(storage):
    streamed = set(_streamed_tables(storage).values())
    assert {"charging-sessions", "dtc-history", "drivers"} <= streamed
    # delta 4 dropped warranty-claims from stage 2: no stream there.
    assert "warranty-claims" not in streamed


def test_not_yet_streams_are_exactly_the_missing_tables(storage):
    streamed = set(_streamed_tables(storage).values())
    assert {s for s in _ADP_TRANSFORMER_STREAMS if s not in streamed} == _ADP_STREAMS_NOT_YET_IN_CMS


def test_reader_counts(storage, subscriptions):
    counts = count_readers(storage, [subscriptions], _ADP_TRANSFORMER_STREAMS)
    assert {s: n for s, n in counts.items() if n} == _EXPECTED_READERS


def test_no_stream_over_budget(storage, subscriptions):
    counts = count_readers(storage, [subscriptions], _ADP_TRANSFORMER_STREAMS)
    assert over_budget(counts) == {}


def test_budget_check_refuses_a_third_reader(storage, subscriptions):
    """A third mapping on safety-events (SafetyEventLatestUpdater, ADP, +1) is caught."""
    mutated = copy.deepcopy(storage)
    events_lid = next(lid for lid, s in _streamed_tables(storage).items() if s == "safety-events")
    mutated["Resources"]["ThirdSafetyEventsReader"] = {
        "Type": "AWS::Lambda::EventSourceMapping",
        "Properties": {"EventSourceArn": {"Fn::GetAtt": [events_lid, "StreamArn"]},
                       "FunctionName": "x", "StartingPosition": "LATEST"},
    }
    assert over_budget(count_readers(mutated, [subscriptions], _ADP_TRANSFORMER_STREAMS)) == {
        "safety-events": 3}


def test_budget_check_refuses_a_third_vehicles_reader_via_the_ssm_key(storage, subscriptions):
    """Review p464 G3 A cycle 1, C1: a mapping that reads the vehicles stream through the
    /platform/<stage>/streams/vehicles SSM parameter is counted (subscriptions + ADP + 1 = 3). Subscriptions' own
    mapping stays on the storage export until M6 (issue 2026-12-22-m1-importer-switch-forces-replacement), so the
    parameter is added here."""
    mutated = copy.deepcopy(subscriptions)
    params = mutated.setdefault("Parameters", {})
    ref = "PlatformStreamsVehiclesParam"
    params[ref] = {"Type": "AWS::SSM::Parameter::Value<String>", "Default": f"/platform/{_STAGE}/streams/vehicles"}
    mutated["Resources"]["ThirdVehiclesReader"] = {
        "Type": "AWS::Lambda::EventSourceMapping",
        "Properties": {"EventSourceArn": {"Ref": ref}, "FunctionName": "x", "StartingPosition": "LATEST"},
    }
    assert over_budget(count_readers(storage, [mutated], _ADP_TRANSFORMER_STREAMS)) == {"vehicles": 3}


def test_an_ssm_ref_to_a_non_stream_key_is_refused(storage, subscriptions):
    """The resolver attributes only the two stream keys; any other SSM Ref fails loudly."""
    mutated = copy.deepcopy(subscriptions)
    mutated.setdefault("Parameters", {})["OtherKey"] = {
        "Type": "AWS::SSM::Parameter::Value<String>", "Default": f"/platform/{_STAGE}/tables/vehicles"}
    mutated["Resources"]["OddReader"] = {
        "Type": "AWS::Lambda::EventSourceMapping",
        "Properties": {"EventSourceArn": {"Ref": "OtherKey"}, "FunctionName": "x", "StartingPosition": "LATEST"},
    }
    with pytest.raises(AssertionError, match="cannot resolve stream"):
        count_readers(storage, [mutated], _ADP_TRANSFORMER_STREAMS)


def test_budget_counts_adp_on_the_stage_e_streams(storage, subscriptions):
    """Two CMS mappings on vehicle-moves are a third reader once ADP's is counted.

    With the stale pin (before 2026-12-07) ADP's reader of the three stage E
    streams was not counted, so this read as 2 and passed."""
    mutated = copy.deepcopy(storage)
    moves_lid = next(lid for lid, s in _streamed_tables(storage).items() if s == "vehicle-moves")
    for i in (1, 2):
        mutated["Resources"][f"CmsMovesReader{i}"] = {
            "Type": "AWS::Lambda::EventSourceMapping",
            "Properties": {"EventSourceArn": {"Fn::GetAtt": [moves_lid, "StreamArn"]},
                           "FunctionName": "x", "StartingPosition": "LATEST"},
        }
    assert over_budget(count_readers(mutated, [subscriptions], _ADP_TRANSFORMER_STREAMS)) == {
        "vehicle-moves": 3}


#: Anything in this repo that can create a DynamoDB stream reader.
_READER_TOKENS = re.compile(
    r"DynamoEventSource\(|add_event_source_mapping\(|CfnEventSourceMapping\(|EventSourceMapping\("
    r"|create_event_source_mapping|create-event-source-mapping|AWS::Lambda::EventSourceMapping"
    r"|CfnPipe\(|kinesis_stream="
)
#: The files that may, with their exact count of reader-creating calls. The two
#: stacks above are the ones this module synthesizes, so every reader they hold
#: is counted per stream; a reader anywhere else would be invisible to the count.
_READER_SITES: dict[str, int] = {
    "deployment/stacks/storage_stack.py": 4,
    "deployment/stacks/subscriptions_stack.py": 1,
    # SDV OTA v1a: the critical-event forwarder's reader of the critical-events stream (the only reader of that
    # stream in this repo; recheck its reader count when the critical-events engine lands) plus the ota-control MSK
    # mapping, which the token pattern also matches.
    "deployment/stacks/ota_stack.py": 2,
}
_SCAN_SUFFIXES = {".py", ".ts", ".js", ".sh", ".json", ".yaml", ".yml"}
_SKIP_DIRS = {".git", ".venv", "node_modules", "cdk.out", "build", "dist", "__pycache__", "tests"}
# Spec records that match the reader tokens but create no mapping on a CMS stream (a live probe expected to be denied).
# Skipped by exact path, so any other .kiro script that creates a reader is still counted (review G3 A c2 S1).
_SKIP_FILES = {".kiro/specs/2026-12-18-ota-detection-denied-probes/live/probe_denied.sh"}


def test_no_stream_reader_is_created_outside_the_counted_stacks():
    """Review G3 area B cycle 1, W2: a third safety-events reader added in another
    stack (flink_stack.py) passed every synth-based check. Scan the whole repo."""
    repo = _DEPLOYMENT.parent
    found: dict[str, int] = {}
    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for name in filenames:
            path = Path(dirpath) / name
            if path.suffix not in _SCAN_SUFFIXES or name.startswith("test_"):
                continue
            try:
                text = path.read_text(errors="ignore")
            except OSError:
                continue
            rel = path.relative_to(repo).as_posix()
            if rel in _SKIP_FILES:
                continue
            n = len(_READER_TOKENS.findall(text))
            if n:
                found[rel] = n
    assert found == _READER_SITES


def _adp_source() -> Path | None:
    # Same default as deployment/scripts/tests/test_record_coverage.py: the sibling checkout.
    root = Path(os.environ.get(
        "ADP_REPO_ROOT", _DEPLOYMENT.parent.parent / "automotive-data-platform-on-aws")).expanduser()
    p = root / "platform-foundation" / "stacks" / "optional" / "cms_ingest_source_stack.py"
    return p if p.is_file() else None


def test_adp_pin_matches_adp_source():
    src = _adp_source()
    if src is None:
        pytest.skip("ADP source not reachable; set ADP_REPO_ROOT to compare the pin")
    keys = {
        n.value for n in ast.walk(ast.parse(src.read_text()))
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
        and re.fullmatch(r"cms_[a-z_]+_stream_arn", n.value)
    }
    streams = {re.fullmatch(r"cms_([a-z_]+)_stream_arn", k).group(1).replace("_", "-") for k in keys}
    assert streams == _ADP_TRANSFORMER_STREAMS
