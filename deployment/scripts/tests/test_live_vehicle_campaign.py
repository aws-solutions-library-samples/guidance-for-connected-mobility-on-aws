# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for deployment/scripts/live_vehicle_campaign.py — task 5.5.

All tests use moto (``mock_aws``) with dummy AWS credentials so no real
AWS calls are ever made.  The ``run()`` function accepts an injected boto3
session so tests can pass a moto-backed session directly without touching
the process-level read-only guard (that lives in ``main()``).

Properties tested
-----------------
T1 ``test_dry_run_makes_no_write_call``
    In dry-run mode, the campaigns table is empty after the call.

T2 ``test_dry_run_names_every_live_car``
    The printed output contains the VIN of every live roster car.

T3 ``test_apply_creates_one_item_per_live_car``
    With ``apply=True``, exactly one campaign item is written per live car.

T4 ``test_apply_items_are_running_with_nonempty_signals``
    Each written item has ``status='RUNNING'`` and non-empty ``signalsToCollect``.

T5 ``test_apply_covers_vin_finds_each_live_car``
    For each live car the full ``covers_vin`` check returns True after apply.

T6 ``test_dry_run_with_no_live_cars_is_harmless``
    When the roster is empty the dry run exits without error and names zero cars.

T7 ``test_apply_with_no_live_cars_writes_nothing``
    An empty roster produces zero puts in apply mode.

T8 ``test_provisioning_rows_are_not_included``
    Rows with state='provisioning' must be skipped.

T9 ``test_apply_signals_to_collect_are_numbers``
    ``signalsToCollect`` contains Decimal/int values that Integer.parseInt can parse,
    not FQN strings (S-C6 fix).

T10 ``test_main_dry_run_guard_refuses_write`` (subprocess)
    ``main()`` in dry-run mode raises ReadOnlyViolation if a write call is made.
    Catches M12 (drop the dry-run guard).

T11 ``test_main_apply_allowlist_is_exactly_put_item`` (subprocess)
    ``main()`` in apply mode allows only PutItem; any other mutating call raises.
    Catches M16 (widen the allowlist).
"""
from __future__ import annotations

import importlib
import io
import json
import os
import subprocess
import sys
import textwrap
from decimal import Decimal

import boto3
import pytest
from moto import mock_aws

# ── sys.path setup ─────────────────────────────────────────────────────────
_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

# Add main_api package dir so '_lib.campaign_coverage' resolves.
_MAIN_API_DIR = os.path.abspath(os.path.join(
    _HERE, "..", "..", "..", "modules", "cms_ui", "source", "handlers", "main_api"
))
if _MAIN_API_DIR not in sys.path:
    sys.path.insert(0, _MAIN_API_DIR)

_STAGE = "test"
_REGION = "us-west-2"
_PLAN_TABLE = f"cms-{_STAGE}-storage-live-plan"
_CAMPAIGNS_TABLE = f"cms-{_STAGE}-campaigns"
_CATALOG_TABLE = f"cms-{_STAGE}-signal-catalog"


# ── Fixtures ────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def aws_creds(monkeypatch):
    """Use dummy credentials so moto intercepts all boto3 calls."""
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", _REGION)


@pytest.fixture
def _mod():
    """Fresh import of live_vehicle_campaign for each test."""
    sys.modules.pop("live_vehicle_campaign", None)
    return importlib.import_module("live_vehicle_campaign")


def _make_live_row(i: int) -> dict:
    """Return a roster row shaped like a real live-plan item."""
    fleet = "demo-city-vehicles" if i % 3 == 0 else "demo-field-service"
    vin = f"MRDTEST{i:05d}"
    vid = f"VEH-TEST-{i:04d}"
    return {
        "planDate": "roster",
        "sk": vid,
        "vehicleId": vid,
        "vin": vin,
        "fleetId": fleet,
        "mode": "fwe",
        "rank": Decimal(str(i)),
        "state": "live",
        "addedAt": "2026-10-01",
        "batteryCapacityKwh": Decimal("75"),
        "locationId": f"loc-{i}",
        "fuelType": "electric",
        "mintedByRoster": True,
    }


def _catalog_rows() -> list[dict]:
    """Return minimal signal catalog rows for the D8 FQN set."""
    # Load the actual seed so we use the real IDs for every FQN.
    seed_path = os.path.join(_SCRIPTS, "signal_catalog_seed.json")
    with open(seed_path) as f:
        seed = json.load(f)
    return [it for it in seed if "vss_path" in it and "signal_id" in it]


@pytest.fixture
def tables():
    """Provide real moto DynamoDB tables for the test stage."""
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name=_REGION)

        # Live-plan table: planDate (HASH) + sk (RANGE)
        ddb.create_table(
            TableName=_PLAN_TABLE,
            KeySchema=[
                {"AttributeName": "planDate", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "planDate", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        # Campaigns table: campaignId (HASH) + targetArn-index GSI
        ddb.create_table(
            TableName=_CAMPAIGNS_TABLE,
            KeySchema=[
                {"AttributeName": "campaignId", "KeyType": "HASH"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "campaignId", "AttributeType": "S"},
                {"AttributeName": "targetArn", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "targetArn-index",
                    "KeySchema": [
                        {"AttributeName": "targetArn", "KeyType": "HASH"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        # Signal catalog table (needed for S-C6 fix — run() queries it in apply mode)
        ddb.create_table(
            TableName=_CATALOG_TABLE,
            KeySchema=[
                {"AttributeName": "vss_path", "KeyType": "HASH"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "vss_path", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        # Seed catalog rows so _build_signal_ids resolves every D8 FQN.
        catalog_tbl = ddb.Table(_CATALOG_TABLE)
        for row in _catalog_rows():
            catalog_tbl.put_item(Item={
                "vss_path": row["vss_path"],
                "signal_id": Decimal(str(row["signal_id"])),
                "json_field": row.get("json_field", ""),
            })

        yield ddb


def _populate_roster(ddb, rows: list[dict]) -> None:
    plan_tbl = ddb.Table(_PLAN_TABLE)
    for row in rows:
        plan_tbl.put_item(Item=row)


def _run(mod, ddb, apply: bool) -> tuple[list[str], str]:
    """Call run() with a moto session; capture stdout."""
    session = boto3.Session(region_name=_REGION)
    output = io.StringIO()
    vins = mod.run(
        stage=_STAGE,
        apply=apply,
        session=session,
        print_fn=lambda *args: print(*args, file=output),
    )
    return vins, output.getvalue()


# ── T1: dry run makes no write call ─────────────────────────────────────────

def test_dry_run_makes_no_write_call(_mod, tables):
    """Dry run must leave the campaigns table empty.

    Mutation M1 / M12: call put_item unconditionally, or drop the guard
    → campaigns table gains items → assertion fails.
    """
    n_cars = 5
    _populate_roster(tables, [_make_live_row(i) for i in range(n_cars)])

    vins, _ = _run(_mod, tables, apply=False)

    resp = tables.Table(_CAMPAIGNS_TABLE).scan(Select="COUNT")
    assert resp["Count"] == 0, (
        f"Dry run wrote {resp['Count']} item(s) to campaigns table — "
        "a write call slipped through the dry-run guard."
    )


# ── T2: dry run names every live car ─────────────────────────────────────────

def test_dry_run_names_every_live_car(_mod, tables):
    """The printed output must contain the VIN of every live car."""
    rows = [_make_live_row(i) for i in range(4)]
    _populate_roster(tables, rows)

    vins, output = _run(_mod, tables, apply=False)

    for row in rows:
        assert row["vin"] in output, (
            f"VIN {row['vin']!r} not found in dry-run output.\n"
            f"Output:\n{output}"
        )
    assert set(vins) == {r["vin"] for r in rows}


# ── T3: apply creates one item per live car ────────────────────────────────

def test_apply_creates_one_item_per_live_car(_mod, tables):
    """apply=True must produce exactly one campaign item per live car.

    Mutation M2: skip put_item for one car
    → that car's targetArn is missing → assertion fails.
    """
    n_cars = 3
    rows = [_make_live_row(i) for i in range(n_cars)]
    _populate_roster(tables, rows)

    _run(_mod, tables, apply=True)

    items = tables.Table(_CAMPAIGNS_TABLE).scan()["Items"]
    written_targets = {it["targetArn"] for it in items}
    for row in rows:
        expected = f"vehicle:{row['vin']}"
        assert expected in written_targets, (
            f"No campaign item for live car {row['vin']!r} "
            f"(targetArn {expected!r} absent). "
            f"Written targets: {sorted(written_targets)}"
        )
    assert len(items) == n_cars, (
        f"Expected {n_cars} items, got {len(items)}: "
        f"{[it['campaignId'] for it in items]}"
    )


# ── T4: items are RUNNING with non-empty signals ───────────────────────────

def test_apply_items_are_running_with_nonempty_signals(_mod, tables):
    """Every written item has status=RUNNING and non-empty signalsToCollect.

    Mutation M3: status='SUSPENDED' → covers_vin fails → assertion fails.
    Mutation M4: signalsToCollect=[] → covers_vin fails → assertion fails.
    Mutation M15 (template signalsToCollect=[]): this test would catch it
    because signalsToCollect would be empty in the written item.
    """
    _populate_roster(tables, [_make_live_row(0), _make_live_row(1)])

    _run(_mod, tables, apply=True)

    items = tables.Table(_CAMPAIGNS_TABLE).scan()["Items"]
    assert items, "No campaign items were written."
    for item in items:
        assert item.get("status") == "RUNNING", (
            f"Item {item['campaignId']!r} has status={item.get('status')!r}; "
            "expected 'RUNNING' — covers_vin checks for exactly this value."
        )
        signals = item.get("signalsToCollect")
        assert signals, (
            f"Item {item['campaignId']!r} has empty signalsToCollect — "
            "covers_vin would return False for this car."
        )


# ── T5: covers_vin returns True for each live car after apply ───────────────

def test_apply_covers_vin_finds_each_live_car(_mod, tables):
    """End-to-end: covers_vin must return True for every live car after apply."""
    rows = [_make_live_row(i) for i in range(3)]
    _populate_roster(tables, rows)
    _run(_mod, tables, apply=True)

    import importlib.util  # noqa: PLC0415
    _cov_path = os.path.join(_MAIN_API_DIR, "_lib", "campaign_coverage.py")
    _spec = importlib.util.spec_from_file_location("main_api__lib.campaign_coverage", _cov_path)
    _cov_mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_cov_mod)
    covers_vin = _cov_mod.covers_vin

    campaigns_tbl = tables.Table(_CAMPAIGNS_TABLE)
    for row in rows:
        result = covers_vin(row["vin"], row["fleetId"], campaigns_tbl)
        assert result is True, (
            f"covers_vin returned {result!r} for vin={row['vin']!r} after apply. "
            "The live-vehicle campaign does not satisfy the covers_vin check."
        )


# ── T6: empty roster is harmless in dry run ───────────────────────────────

def test_dry_run_with_no_live_cars_is_harmless(_mod, tables):
    """An empty roster must not error and must name zero cars."""
    vins, output = _run(_mod, tables, apply=False)
    assert vins == [], f"Expected empty VIN list, got {vins}"
    assert "0 car" in output, f"Expected '0 car' in output; got:\n{output}"


# ── T7: empty roster in apply mode writes nothing ─────────────────────────

def test_apply_with_no_live_cars_writes_nothing(_mod, tables):
    """Zero live cars → zero puts."""
    _run(_mod, tables, apply=True)
    resp = tables.Table(_CAMPAIGNS_TABLE).scan(Select="COUNT")
    assert resp["Count"] == 0


# ── T8: provisioning rows are not treated as live ─────────────────────────

def test_provisioning_rows_are_not_included(_mod, tables):
    """Rows with state='provisioning' must be skipped."""
    live_row = _make_live_row(0)
    prov_row = dict(_make_live_row(1), state="provisioning")
    _populate_roster(tables, [live_row, prov_row])

    vins, output = _run(_mod, tables, apply=False)

    assert live_row["vin"] in output, "Live car absent from dry-run output."
    assert prov_row["vin"] not in output, (
        f"Provisioning car {prov_row['vin']!r} appeared in dry-run output — "
        "it should be skipped."
    )
    assert vins == [live_row["vin"]]


# ── T9: signalsToCollect are catalog signal IDs (Numbers), not FQN strings ──

def test_apply_signals_to_collect_are_numbers(_mod, tables):
    """signalsToCollect must be a list of Numbers (Decimal), not FQN strings.

    CampaignSyncProcessor.buildScheme calls Integer.parseInt(sigVal.n()) for
    each entry.  An FQN string would raise and cause the campaign to be skipped
    silently (S-C6 fix — catches M14 where signalsToCollect=['not-a-signal-id']).

    Also asserts the list equals [catalog_id(fqn) for fqn in D8] exactly (W-c fix).

    Mutation M14: signalsToCollect = ["not-a-signal-id"]
    → fails because the first element is a str, not Decimal.
    Mutation M15: template signalsToCollect = []
    → fails because signalsToCollect is empty.
    Mutation R2-s2: _build_signal_ids returns wrong IDs (e.g. all multiplied by 2)
    → fails because actual_ids != expected_ids.
    """
    _populate_roster(tables, [_make_live_row(0)])
    _run(_mod, tables, apply=True)

    items = tables.Table(_CAMPAIGNS_TABLE).scan()["Items"]
    assert items, "No campaign items were written."

    # Build expected list: catalog_id(fqn) for each fqn in D8_LIVE_CAMPAIGN_SIGNALS, in order.
    _lib = os.path.join(_SCRIPTS, "_lib")
    if _lib not in sys.path:
        sys.path.insert(0, _lib)
    import d8_signals as _d8  # noqa: PLC0415
    seed_path = os.path.join(_SCRIPTS, "signal_catalog_seed.json")
    with open(seed_path) as _f:
        _seed = json.load(_f)
    catalog_map = {r["vss_path"]: int(r["signal_id"]) for r in _seed if "vss_path" in r and "signal_id" in r}
    expected_ids = [catalog_map[fqn] for fqn in _d8.D8_LIVE_CAMPAIGN_SIGNALS]

    for item in items:
        signals = item.get("signalsToCollect", [])
        assert signals, (
            f"signalsToCollect is empty for {item['campaignId']!r}"
        )
        for entry in signals:
            assert isinstance(entry, Decimal), (
                f"signalsToCollect entry {entry!r} is {type(entry).__name__}, "
                "expected Decimal (Number). "
                "CampaignSyncProcessor.buildScheme requires Integer.parseInt(sigVal.n())."
            )
            assert int(entry) > 0, (
                f"Signal ID {entry!r} is ≤ 0 — not a valid catalog signal_id."
            )

        # Exact equality: must equal [catalog_id(fqn) for fqn in D8], in order.
        actual_ids = [int(s) for s in signals]
        assert actual_ids == expected_ids, (
            f"signalsToCollect for {item['campaignId']!r} does not equal "
            "[catalog_id(fqn) for fqn in D8_LIVE_CAMPAIGN_SIGNALS].\n"
            f"Expected {expected_ids}\nGot      {actual_ids}"
        )


# ── T9b: an unresolved D8 FQN raises and writes nothing (W-c fix) ───────────

def test_apply_missing_fqn_raises_and_writes_nothing(_mod, tables):
    """If the catalog is missing a D8 FQN, _build_signal_ids must raise
    (fail closed) and the campaigns table must remain empty.

    Mutation R2-s1: _build_signal_ids fails open on unresolved FQNs
    → the missing FQN is silently skipped or replaced with 0
    → a campaign item is written → assertion "Count == 0" fails.
    """
    _populate_roster(tables, [_make_live_row(0)])

    # Remove the first D8 FQN from the catalog so _build_signal_ids can't resolve it.
    _lib = os.path.join(_SCRIPTS, "_lib")
    if _lib not in sys.path:
        sys.path.insert(0, _lib)
    import d8_signals as _d8  # noqa: PLC0415
    missing_fqn = _d8.D8_LIVE_CAMPAIGN_SIGNALS[0]
    tables.Table(_CATALOG_TABLE).delete_item(Key={"vss_path": missing_fqn})

    session = boto3.Session(region_name=_REGION)
    with pytest.raises(RuntimeError, match=missing_fqn):
        _mod.run(
            stage=_STAGE,
            apply=True,
            session=session,
            print_fn=lambda *_: None,
        )

    resp = tables.Table(_CAMPAIGNS_TABLE).scan(Select="COUNT")
    assert resp["Count"] == 0, (
        f"_build_signal_ids failure should write nothing; "
        f"campaigns table has {resp['Count']} item(s)."
    )


# ── T12: dry run resolves catalog IDs and prints them (W-d fix) ──────────────

def test_dry_run_resolves_and_prints_catalog_ids(_mod, tables):
    """Dry run must resolve D8 FQNs to catalog IDs and print them.

    The lane notes plan the dry run as the read-only live check that catches
    an unresolvable FQN *before* --apply.  Without catalog resolution the dry
    run passes even if the catalog lacks a D8 row, and the first failure is at
    --apply time in a write-permitted process.

    Mutation W-d-m1: dry run returns before _build_signal_ids (current code)
    → no catalog IDs in output → assertion "str(expected_id) in output" fails.
    """
    _populate_roster(tables, [_make_live_row(0)])

    _lib = os.path.join(_SCRIPTS, "_lib")
    if _lib not in sys.path:
        sys.path.insert(0, _lib)
    import d8_signals as _d8  # noqa: PLC0415
    seed_path = os.path.join(_SCRIPTS, "signal_catalog_seed.json")
    with open(seed_path) as _f:
        _seed = json.load(_f)
    catalog_map = {r["vss_path"]: int(r["signal_id"]) for r in _seed if "vss_path" in r and "signal_id" in r}
    expected_id = str(catalog_map[_d8.D8_LIVE_CAMPAIGN_SIGNALS[0]])

    vins, output = _run(_mod, tables, apply=False)

    assert expected_id in output, (
        f"Dry run did not print catalog ID {expected_id!r} for the first D8 FQN.\n"
        "Dry run must resolve and print the signal IDs so operators can verify\n"
        "the catalog is populated before running --apply.\n"
        f"Output:\n{output}"
    )


def test_dry_run_missing_fqn_exits_nonzero(_mod, tables):
    """Dry run must raise RuntimeError if the catalog is missing a D8 FQN
    (when the roster is non-empty, so catalog resolution is attempted).

    Mutation W-d-m1: dry run returns early, never reads the catalog
    → missing FQN is not detected until --apply time.
    """
    _populate_roster(tables, [_make_live_row(0)])  # roster must be non-empty
    _lib = os.path.join(_SCRIPTS, "_lib")
    if _lib not in sys.path:
        sys.path.insert(0, _lib)
    import d8_signals as _d8  # noqa: PLC0415

    missing_fqn = _d8.D8_LIVE_CAMPAIGN_SIGNALS[0]
    tables.Table(_CATALOG_TABLE).delete_item(Key={"vss_path": missing_fqn})

    session = boto3.Session(region_name=_REGION)
    with pytest.raises(RuntimeError, match=missing_fqn):
        _mod.run(
            stage=_STAGE,
            apply=False,
            session=session,
            print_fn=lambda *_: None,
        )


def test_main_dry_run_guard_refuses_write(tmp_path):
    """main() in dry-run mode must install the process guard so writes raise.

    The probe calls main() (dry run), then tries a write.  If main() installed
    the guard, the write raises ReadOnlyViolation.

    Mutation M12: main() skips install_process_guard()
    → the write succeeds instead of raising
    → probe exits 2 → this test fails with 'GUARD_MISSED'.
    """
    probe = textwrap.dedent(f"""\
        import sys, os
        sys.path.insert(0, {_SCRIPTS!r})
        sys.path.insert(0, os.path.join({_SCRIPTS!r}, '_lib'))

        import boto3
        from moto import mock_aws
        from readonly_guard import ReadOnlyViolation

        os.environ.update({{
            'AWS_ACCESS_KEY_ID': 'testing',
            'AWS_SECRET_ACCESS_KEY': 'testing',
            'AWS_DEFAULT_REGION': 'us-west-2',
        }})

        with mock_aws():
            ddb = boto3.resource('dynamodb', region_name='us-west-2')
            for tname, pk, sk in [
                ('cms-test-storage-live-plan', 'planDate', 'sk'),
                ('cms-test-campaigns', 'campaignId', None),
                ('cms-test-signal-catalog', 'vss_path', None),
            ]:
                ks = [{{'AttributeName': pk, 'KeyType': 'HASH'}}]
                ad = [{{'AttributeName': pk, 'AttributeType': 'S'}}]
                if sk:
                    ks.append({{'AttributeName': sk, 'KeyType': 'RANGE'}})
                    ad.append({{'AttributeName': sk, 'AttributeType': 'S'}})
                ddb.create_table(
                    TableName=tname,
                    KeySchema=ks,
                    AttributeDefinitions=ad,
                    BillingMode='PAY_PER_REQUEST',
                )

            # Call main() in dry-run mode — this must install the process guard
            # (unless M12 is present, in which case it does not).
            from live_vehicle_campaign import main
            rc = main(['--stage', 'test'])
            if rc != 0:
                print(f'main() returned {{rc}} — expected 0 for empty roster', file=sys.stderr)
                sys.exit(5)

            # Now try a write in the same process — should raise if guard was installed.
            session = boto3.Session(region_name='us-west-2')
            tbl = session.resource('dynamodb').Table('cms-test-campaigns')
            try:
                tbl.put_item(Item={{'campaignId': 'probe', 'targetArn': 'vehicle:VIN0'}})
                print('GUARD_MISSED: put_item succeeded after main() dry run', file=sys.stderr)
                sys.exit(2)
            except ReadOnlyViolation:
                print('GUARD_OK: ReadOnlyViolation raised as expected')
                sys.exit(0)
            except Exception as exc:
                print(f'UNEXPECTED_ERROR: {{type(exc).__name__}}: {{exc}}', file=sys.stderr)
                sys.exit(3)
    """)
    probe_file = tmp_path / "probe_guard.py"
    probe_file.write_text(probe)

    result = subprocess.run(
        [sys.executable, str(probe_file)],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "AWS_ACCESS_KEY_ID": "testing",
            "AWS_SECRET_ACCESS_KEY": "testing",
            "AWS_DEFAULT_REGION": "us-west-2",
            "AWS_CONFIG_FILE": "/dev/null",
        },
    )
    assert result.returncode == 0, (
        f"Dry-run guard probe failed (returncode={result.returncode}).\n"
        f"stdout: {result.stdout}\n"
        f"stderr: {result.stderr}\n"
        "If GUARD_MISSED appears: main() is not calling install_process_guard() "
        "(mutation M12 is present or was not fixed)."
    )
    assert "GUARD_OK" in result.stdout, (
        f"Guard confirmation string absent from stdout.\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}"
    )


# ── T11: main() apply allowlist is exactly PutItem — catches M16 ────────────

def test_main_apply_allowlist_is_exactly_put_item(tmp_path):
    """main() in apply mode must allow only PutItem; DeleteItem/UpdateItem raise.

    The probe calls main(--apply) with a seeded roster and catalog, then tries
    a DeleteItem.  If main() installed the allowlist correctly (PutItem only),
    DeleteItem raises.

    Mutation M16: apply allowlist widened to include DeleteItem/UpdateItem
    → main() installs a permissive guard
    → the probe's DeleteItem call succeeds instead of raising
    → probe exits 3 → this test fails with 'DELETE_ALLOWED'.
    """
    # Build the catalog JSON inline so the probe script doesn't need to open files.
    import json as _json  # noqa: PLC0415
    seed_path = os.path.join(_SCRIPTS, "signal_catalog_seed.json")
    with open(seed_path) as _f:
        catalog_rows = [it for it in _json.load(_f) if "vss_path" in it and "signal_id" in it]
    catalog_json = _json.dumps(catalog_rows[:5])  # minimal — just enough to pass resolve

    probe = textwrap.dedent(f"""\
        import sys, os, json
        sys.path.insert(0, {_SCRIPTS!r})
        sys.path.insert(0, os.path.join({_SCRIPTS!r}, '_lib'))

        import boto3
        from moto import mock_aws
        from decimal import Decimal
        from readonly_guard import ReadOnlyViolation

        CATALOG_ROWS = json.loads({catalog_json!r})

        os.environ.update({{
            'AWS_ACCESS_KEY_ID': 'testing',
            'AWS_SECRET_ACCESS_KEY': 'testing',
            'AWS_DEFAULT_REGION': 'us-west-2',
        }})

        with mock_aws():
            ddb = boto3.resource('dynamodb', region_name='us-west-2')
            # plan table
            ddb.create_table(
                TableName='cms-test-storage-live-plan',
                KeySchema=[
                    {{'AttributeName': 'planDate', 'KeyType': 'HASH'}},
                    {{'AttributeName': 'sk', 'KeyType': 'RANGE'}},
                ],
                AttributeDefinitions=[
                    {{'AttributeName': 'planDate', 'AttributeType': 'S'}},
                    {{'AttributeName': 'sk', 'AttributeType': 'S'}},
                ],
                BillingMode='PAY_PER_REQUEST',
            )
            # campaigns table with targetArn GSI
            ddb.create_table(
                TableName='cms-test-campaigns',
                KeySchema=[{{'AttributeName': 'campaignId', 'KeyType': 'HASH'}}],
                AttributeDefinitions=[
                    {{'AttributeName': 'campaignId', 'AttributeType': 'S'}},
                    {{'AttributeName': 'targetArn', 'AttributeType': 'S'}},
                ],
                GlobalSecondaryIndexes=[{{
                    'IndexName': 'targetArn-index',
                    'KeySchema': [{{'AttributeName': 'targetArn', 'KeyType': 'HASH'}}],
                    'Projection': {{'ProjectionType': 'ALL'}},
                }}],
                BillingMode='PAY_PER_REQUEST',
            )
            # catalog table — seed with real data so _build_signal_ids resolves
            cat_tbl = ddb.create_table(
                TableName='cms-test-signal-catalog',
                KeySchema=[{{'AttributeName': 'vss_path', 'KeyType': 'HASH'}}],
                AttributeDefinitions=[{{'AttributeName': 'vss_path', 'AttributeType': 'S'}}],
                BillingMode='PAY_PER_REQUEST',
            )
            # Need ALL D8 signals in the catalog, load full seed.
            import json as _json
            full_seed = _json.load(open({seed_path!r}))
            for it in full_seed:
                if 'vss_path' in it and 'signal_id' in it:
                    cat_tbl.put_item(Item={{
                        'vss_path': it['vss_path'],
                        'signal_id': Decimal(str(it['signal_id'])),
                    }})

            # Add one live car to the roster so main() has something to do.
            plan_tbl = ddb.Table('cms-test-storage-live-plan')
            plan_tbl.put_item(Item={{
                'planDate': 'roster', 'sk': 'VEH-TEST-0001',
                'vehicleId': 'VEH-TEST-0001', 'vin': 'MRDTEST00001',
                'fleetId': 'demo-city', 'mode': 'fwe',
                'state': 'live', 'addedAt': '2026-10-01',
            }})

            # Also pre-create the campaign item that would normally be written
            # so we have a target for the DeleteItem probe after main() runs.
            campaigns_tbl = ddb.Table('cms-test-campaigns')
            campaigns_tbl.put_item(Item={{
                'campaignId': 'probe-target',
                'targetArn': 'vehicle:PROBE',
            }})

            # Call main() in apply mode — installs the allowlist guard.
            from live_vehicle_campaign import main
            rc = main(['--stage', 'test', '--apply'])
            if rc != 0:
                print(f'main() returned {{rc}}', file=sys.stderr)
                sys.exit(5)

            # Try a DeleteItem — must be blocked by the allowlist.
            session = boto3.Session(region_name='us-west-2')
            tbl = session.resource('dynamodb').Table('cms-test-campaigns')
            try:
                tbl.delete_item(Key={{'campaignId': 'probe-target'}})
                print('DELETE_ALLOWED: DeleteItem succeeded — allowlist is too wide', file=sys.stderr)
                sys.exit(3)
            except ReadOnlyViolation:
                pass  # expected — fall through to UpdateItem probe
            except Exception as exc:
                print(f'UNEXPECTED_ERROR_DELETE: {{type(exc).__name__}}: {{exc}}', file=sys.stderr)
                sys.exit(4)

            # Try an UpdateItem — must also be blocked (R2-s3 fix).
            try:
                tbl.update_item(
                    Key={{'campaignId': 'probe-target'}},
                    UpdateExpression='SET #x = :v',
                    ExpressionAttributeNames={{'#x': 'probeAttr'}},
                    ExpressionAttributeValues={{':v': 'probe'}},
                )
                print('UPDATE_ALLOWED: UpdateItem succeeded — allowlist is too wide (R2-s3)', file=sys.stderr)
                sys.exit(6)
            except ReadOnlyViolation:
                print('BOTH_BLOCKED_OK')
                sys.exit(0)
            except Exception as exc:
                print(f'UNEXPECTED_ERROR_UPDATE: {{type(exc).__name__}}: {{exc}}', file=sys.stderr)
                sys.exit(7)
    """)
    probe_file = tmp_path / "probe_allowlist.py"
    probe_file.write_text(probe)

    result = subprocess.run(
        [sys.executable, str(probe_file)],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "AWS_ACCESS_KEY_ID": "testing",
            "AWS_SECRET_ACCESS_KEY": "testing",
            "AWS_DEFAULT_REGION": "us-west-2",
            "AWS_CONFIG_FILE": "/dev/null",
        },
    )
    assert result.returncode == 0, (
        f"Apply-allowlist probe failed (returncode={result.returncode}).\n"
        f"stdout: {result.stdout}\n"
        f"stderr: {result.stderr}\n"
        "If DELETE_ALLOWED: the allowlist permits DeleteItem (M16 not fixed). "
        "If UPDATE_ALLOWED: the allowlist permits UpdateItem (R2-s3 not caught)."
    )
    assert "BOTH_BLOCKED_OK" in result.stdout, (
        f"DeleteItem and/or UpdateItem were not both blocked by the allowlist.\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}"
    )


# ── T12-T15: --vin one-car mode (prompt 284) ────────────────────────────────

_VEHICLES_TABLE = f"cms-{_STAGE}-storage-vehicles"
_ONE_VIN = "MRDCW01TEST0000001"


def _vehicles(ddb, rows: list[dict]):
    tbl = ddb.create_table(
        TableName=_VEHICLES_TABLE,
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    for row in rows:
        tbl.put_item(Item=row)
    return tbl


def _run_vin(mod, apply: bool, vin: str) -> tuple[list[str], str]:
    output = io.StringIO()
    vins = mod.run(
        stage=_STAGE, apply=apply, session=boto3.Session(region_name=_REGION),
        print_fn=lambda *args: print(*args, file=output), vin=vin,
    )
    return vins, output.getvalue()


def test_vin_apply_writes_exactly_that_car_not_the_roster(_mod, tables):
    """--vin writes one item for the named car, none for roster cars.

    Mutation: ignore ``vin`` (fall back to the roster) → roster cars get items
    and the named car gets none → fails.
    """
    _populate_roster(tables, [_make_live_row(i) for i in range(3)])
    _vehicles(tables, [{"vehicleId": _ONE_VIN, "vin": _ONE_VIN, "fleetId": "demo-city-public"}])

    vins, _ = _run_vin(_mod, apply=True, vin=_ONE_VIN)

    items = tables.Table(_CAMPAIGNS_TABLE).scan()["Items"]
    assert vins == [_ONE_VIN]
    assert [it["targetArn"] for it in items] == [f"vehicle:{_ONE_VIN}"]
    item = items[0]
    assert item["campaignId"] == f"cms-live-vehicle-signals-{_ONE_VIN}"
    assert item["status"] == "RUNNING"
    assert item["vehicleId"] == _ONE_VIN
    assert item["fleetId"] == "demo-city-public"
    assert item["owner"] == "oem"
    assert len(item["signalsToCollect"]) > 0


def test_vin_dry_run_writes_nothing(_mod, tables):
    _vehicles(tables, [{"vehicleId": _ONE_VIN, "vin": _ONE_VIN}])

    vins, output = _run_vin(_mod, apply=False, vin=_ONE_VIN)

    assert vins == [_ONE_VIN]
    assert _ONE_VIN in output
    assert tables.Table(_CAMPAIGNS_TABLE).scan(Select="COUNT")["Count"] == 0


def test_vin_unknown_car_fails_closed(_mod, tables):
    """A VIN with no vehicles row raises and writes nothing.

    Mutation: build a row from the bare VIN when get_item misses → no raise → fails.
    """
    _vehicles(tables, [])

    with pytest.raises(RuntimeError, match="no row in the vehicles table"):
        _run_vin(_mod, apply=True, vin=_ONE_VIN)
    assert tables.Table(_CAMPAIGNS_TABLE).scan(Select="COUNT")["Count"] == 0


def test_vin_row_with_other_vin_fails_closed(_mod, tables):
    """A vehicles row keyed by the VIN but naming another VIN raises, writes nothing."""
    _vehicles(tables, [{"vehicleId": _ONE_VIN, "vin": "MRDOTHER000000001"}])

    with pytest.raises(RuntimeError, match="names vin"):
        _run_vin(_mod, apply=True, vin=_ONE_VIN)
    assert tables.Table(_CAMPAIGNS_TABLE).scan(Select="COUNT")["Count"] == 0


def test_vin_row_without_vin_attribute_fails_closed(_mod, tables):
    _vehicles(tables, [{"vehicleId": _ONE_VIN}])

    with pytest.raises(RuntimeError, match="names vin"):
        _run_vin(_mod, apply=True, vin=_ONE_VIN)
    assert tables.Table(_CAMPAIGNS_TABLE).scan(Select="COUNT")["Count"] == 0


@pytest.mark.parametrize("empty", ["", "   "])
def test_vin_empty_raises_and_writes_nothing(_mod, tables, empty):
    """An empty --vin (e.g. an unset shell variable) must not widen to the roster.

    Mutation M10: ``if vin:`` / drop the empty check → roster written → fails.
    """
    _populate_roster(tables, [_make_live_row(i) for i in range(3)])
    _vehicles(tables, [])

    with pytest.raises(RuntimeError, match="--vin is empty"):
        _run_vin(_mod, apply=True, vin=empty)
    assert tables.Table(_CAMPAIGNS_TABLE).scan(Select="COUNT")["Count"] == 0


def test_vin_dry_run_reports_existing_row(_mod, tables):
    _vehicles(tables, [{"vehicleId": _ONE_VIN, "vin": _ONE_VIN}])
    tables.Table(_CAMPAIGNS_TABLE).put_item(Item={
        "campaignId": f"cms-live-vehicle-signals-{_ONE_VIN}", "status": "STOPPED",
        "targetArn": f"vehicle:{_ONE_VIN}",
    })

    _, output = _run_vin(_mod, apply=False, vin=_ONE_VIN)

    assert "status=STOPPED (apply overwrites)" in output


@pytest.mark.parametrize("argv_vin, expected", [(_ONE_VIN, _ONE_VIN), (None, None)])
def test_main_passes_vin_to_run(_mod, monkeypatch, argv_vin, expected):
    """main() must hand --vin to run(); without it run() gets vin=None.

    Mutation M9: drop ``vin=args.vin`` → the one-car apply writes the whole roster;
    this test fails.
    """
    import readonly_guard
    monkeypatch.setattr(readonly_guard, "install_process_guard", lambda: None)
    monkeypatch.setattr(readonly_guard, "install_allowlist_guard", lambda allowed: None)
    seen = {}

    def fake_run(**kwargs):
        seen.update(kwargs)
        return []

    monkeypatch.setattr(_mod, "run", fake_run)
    argv = ["--stage", _STAGE] + (["--vin", argv_vin] if argv_vin else [])

    assert _mod.main(argv) == 0
    assert seen.get("vin", "MISSING") == expected
