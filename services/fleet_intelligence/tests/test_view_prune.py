"""Pruning superseded view generations.

Issue: issues/2026-10-06-fi-cache-generations-accumulate/.

Pins:
  1. A prune never deletes the generation the CURRENT manifest names, nor any
     generation newer than it (a refresh still writing its views), and keeps the
     two newest generations older than it. Everything older goes.
  2. It re-reads the manifest rather than trusting the generation this refresh
     wrote, deletes nothing when the manifest is missing or malformed, and never
     touches anything outside the window's generation folders (the manifest,
     the other window, the ADP rollup artifact, unexpected folders).
  3. It is bounded per run, pages through S3 listings, deletes at most 1,000
     keys per call, and never raises.
  4. The refresh prunes only after it succeeded, every window it published, and
     a request still finds its views afterwards.
"""
from __future__ import annotations

import datetime
import gzip
import json
import logging
from unittest.mock import patch

import pytest

from services.fleet_intelligence import index, lifecycle_cache
from services.fleet_intelligence.tests._views import FakeS3, FakeVehiclesDDB, publish_views

_NOW = datetime.datetime(2026, 10, 6, 16, 0, tzinfo=datetime.timezone.utc)
_BUCKET = "cms-staging-athena-results-111111111111-us-east-1"
_OUTPUT_LOC = f"s3://{_BUCKET}/fleet-intelligence/"
_ROOT36 = "fleet-intelligence/_cache/fi-views-v2/w36/"
_ROOT12 = "fleet-intelligence/_cache/fi-views-v2/w12/"
_ROLLUP = "fleet-intelligence/_cache/adp-lifecycle-rollup-v1.json"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", _OUTPUT_LOC)
    monkeypatch.setenv("ADP_REGION", "us-east-1")
    monkeypatch.setenv("FI_WINDOW_MONTHS", "12")
    monkeypatch.setenv("FI_LIFECYCLE_WINDOW_MONTHS", "36")
    monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
    monkeypatch.setattr(lifecycle_cache, "utcnow", lambda: _NOW)


def _gen(minutes: int, suffix: str = "0a0a0a0a") -> str:
    """A generation name ``minutes`` after 2026-10-06T00:00Z (same shape as publish's)."""
    t = datetime.datetime(2026, 10, 6, tzinfo=datetime.timezone.utc) + datetime.timedelta(minutes=minutes)
    return t.strftime("%Y%m%dT%H%M%S%fZ") + "-" + suffix


def _seed(s3: FakeS3, root: str, generations: list[str], objects_per_gen: int = 3) -> None:
    for g in generations:
        for i in range(objects_per_gen):
            s3.objects[(_BUCKET, f"{root}{g}/series/shard-{i:02d}.json.gz")] = b"x"


def _manifest(s3: FakeS3, root: str, generation, schema=lifecycle_cache.VIEWS_SCHEMA_VERSION,
              previous=None) -> None:
    body = {"schemaVersion": schema, "generation": generation}
    if previous is not None:
        body["previousGeneration"] = previous
    s3.objects[(_BUCKET, root + "manifest.json")] = json.dumps(body).encode()


def _left(s3: FakeS3, root: str) -> list[str]:
    return sorted({
        k[len(root):].split("/", 1)[0] for (b, k) in s3.objects
        if b == _BUCKET and k.startswith(root) and "/" in k[len(root):]
    })


# --------------------------------------------------------------------------- #
# 1. What is kept
# --------------------------------------------------------------------------- #
def test_keeps_the_manifest_generation_and_the_two_before_it(env):
    s3 = FakeS3()
    gens = [_gen(m) for m in range(0, 80, 10)]   # 8 generations
    _seed(s3, _ROOT36, gens)
    _manifest(s3, _ROOT36, gens[-1])
    assert lifecycle_cache.prune(36, s3_client=s3) == 5
    assert _left(s3, _ROOT36) == gens[-3:]
    assert (_BUCKET, _ROOT36 + "manifest.json") in s3.objects


def test_never_deletes_a_generation_newer_than_the_manifest(env):
    """Newer ones belong to a refresh still writing its views (or one that failed
    before its manifest); deleting them would leave a manifest pointing at holes."""
    s3 = FakeS3()
    gens = [_gen(m) for m in range(0, 60, 10)]
    _seed(s3, _ROOT36, gens)
    _manifest(s3, _ROOT36, gens[2])
    assert lifecycle_cache.prune(36, s3_client=s3) == 0
    assert _left(s3, _ROOT36) == gens


def test_prunes_relative_to_the_current_manifest_not_its_own_generation(env):
    """Another refresh may have published since: the live generation is whatever
    the manifest names when the prune runs."""
    s3 = FakeS3()
    gens = [_gen(m) for m in range(0, 70, 10)]
    _seed(s3, _ROOT36, gens)
    _manifest(s3, _ROOT36, gens[3])
    lifecycle_cache.prune(36, s3_client=s3)
    assert _left(s3, _ROOT36) == gens[1:]
    assert gens[3] in _left(s3, _ROOT36)


def test_with_two_or_fewer_older_generations_nothing_is_deleted(env):
    s3 = FakeS3()
    gens = [_gen(0), _gen(10), _gen(20)]
    _seed(s3, _ROOT36, gens)
    _manifest(s3, _ROOT36, gens[-1])
    assert lifecycle_cache.prune(36, s3_client=s3) == 0
    assert s3.deletes == []


def test_the_live_generation_survives_when_it_is_the_oldest(env):
    s3 = FakeS3()
    gens = [_gen(m) for m in range(0, 50, 10)]
    _seed(s3, _ROOT36, gens)
    _manifest(s3, _ROOT36, gens[0])
    lifecycle_cache.prune(36, s3_client=s3)
    assert _left(s3, _ROOT36) == gens


def test_the_generation_the_manifest_replaced_is_kept_past_orphan_folders(env):
    """Failed publishes can leave folders between the previous manifest's
    generation and the current one; the replaced generation is still kept (a
    request that read the old manifest a moment ago is reading it)."""
    s3 = FakeS3()
    gens = [_gen(m) for m in range(0, 70, 10)]
    previous, orphans, current = gens[3], gens[4:6], gens[6]
    _seed(s3, _ROOT36, gens)
    _manifest(s3, _ROOT36, current, previous=previous)
    lifecycle_cache.prune(36, s3_client=s3)
    assert _left(s3, _ROOT36) == [previous] + orphans + [current]


@pytest.mark.parametrize("previous", ["../w12/x", "", 7, None])
def test_a_malformed_previous_generation_is_ignored(env, previous):
    s3 = FakeS3()
    gens = [_gen(m) for m in range(0, 60, 10)]
    _seed(s3, _ROOT36, gens)
    s3.objects[(_BUCKET, _ROOT36 + "manifest.json")] = json.dumps(
        {"schemaVersion": 2, "generation": gens[-1], "previousGeneration": previous}
    ).encode()
    assert lifecycle_cache.prune(36, s3_client=s3) == 3
    assert _left(s3, _ROOT36) == gens[-3:]


def test_publish_records_the_generation_it_replaces(env):
    s3 = FakeS3()
    publish_views(s3, _rows(), [], computed_at=_NOW)
    first = s3.manifest(36)
    assert "previousGeneration" not in first
    publish_views(s3, _rows(), [], computed_at=_NOW + datetime.timedelta(minutes=10))
    assert s3.manifest(36)["previousGeneration"] == first["generation"]


def test_a_prune_stops_at_the_refresh_deadline(env):
    s3 = FakeS3()
    gens = [_gen(m) for m in range(0, 80, 10)]
    _seed(s3, _ROOT36, gens)
    _manifest(s3, _ROOT36, gens[-1])
    ticks = iter([100.0, 200.0])
    assert lifecycle_cache.prune(36, s3_client=s3, deadline=150.0, clock=lambda: next(ticks, 999.0)) == 1
    assert _left(s3, _ROOT36) == gens[1:]


def test_the_refresh_passes_its_deadline_to_the_prune(env, monkeypatch):
    seen: list = []
    monkeypatch.setattr(lifecycle_cache, "prune",
                        lambda w, **kw: seen.append((w, kw.get("deadline"), kw.get("clock"))) or 0)
    clock = lambda: 1.0  # noqa: E731
    import boto3 as _real_boto3
    from services.fleet_intelligence.tests._views import put_snapshot, _snapshot_from_rows
    from services.fleet_intelligence import cost_views as _cost_views

    rows = {"lifecycle": _rows(), "tire": []}
    s3 = FakeS3()
    snap = _snapshot_from_rows(_rows(), _NOW, 12)
    put_snapshot(s3, snap, 12)
    with (
        patch.object(index, "_read_portal_rows", lambda **_kw: (rows, None)),
        patch.object(lifecycle_cache, "_client", lambda _c: s3),
        patch.object(lifecycle_cache, "utcnow", lambda: _NOW),
        patch.object(_cost_views, "_utcnow", lambda: _NOW),
        patch.object(_real_boto3, "resource", lambda *_a, **_k: FakeVehiclesDDB()),
    ):
        index._rebuild_views(deadline=840.0, clock=clock)
    assert sorted(seen, key=lambda t: t[0]) == [(12, 840.0, clock), (36, 840.0, clock)]


# --------------------------------------------------------------------------- #
# 2. What is never touched
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("manifest", [
    "missing", "not-json", "no-generation", "bad-generation", "old-schema", "a-list",
])
def test_an_unusable_manifest_deletes_nothing(env, manifest):
    s3 = FakeS3()
    gens = [_gen(m) for m in range(0, 80, 10)]
    _seed(s3, _ROOT36, gens)
    key = (_BUCKET, _ROOT36 + "manifest.json")
    if manifest == "not-json":
        s3.objects[key] = b"{"
    elif manifest == "no-generation":
        s3.objects[key] = json.dumps({"schemaVersion": 2}).encode()
    elif manifest == "bad-generation":
        _manifest(s3, _ROOT36, "../w12/" + gens[-1])
    elif manifest == "old-schema":
        _manifest(s3, _ROOT36, gens[-1], schema=1)
    elif manifest == "a-list":
        s3.objects[key] = json.dumps([gens[-1]]).encode()
    assert lifecycle_cache.prune(36, s3_client=s3) == 0
    assert s3.deletes == []


def test_only_this_windows_generation_objects_are_deleted(env):
    s3 = FakeS3()
    gens = [_gen(m) for m in range(0, 80, 10)]
    _seed(s3, _ROOT36, gens)
    _seed(s3, _ROOT12, gens)
    _manifest(s3, _ROOT36, gens[-1])
    _manifest(s3, _ROOT12, gens[-1])
    s3.objects[(_BUCKET, _ROLLUP)] = b"{}"
    # Sorts before every real generation, so only the name check keeps it.
    s3.objects[(_BUCKET, _ROOT36 + "00000000-stray/x.json.gz")] = b"x"
    s3.objects[(_BUCKET, "fleet-intelligence/athena-result.csv")] = b"x"
    lifecycle_cache.prune(36, s3_client=s3)
    deleted = [k for _, k in s3.deletes]
    assert deleted and all(k.startswith(_ROOT36) for k in deleted)
    assert all(k[len(_ROOT36):].split("/", 1)[0] in gens[:5] for k in deleted)
    assert _left(s3, _ROOT12) == gens
    assert (_BUCKET, _ROLLUP) in s3.objects
    assert (_BUCKET, _ROOT36 + "00000000-stray/x.json.gz") in s3.objects
    assert (_BUCKET, "fleet-intelligence/athena-result.csv") in s3.objects
    assert (_BUCKET, _ROOT36 + "manifest.json") in s3.objects


def test_a_generation_name_sharing_a_prefix_with_another_is_not_swept_with_it(env):
    """Deleting `<gen>/` must not take `<gen>-sibling…` keys (list by `<gen>/`)."""
    s3 = FakeS3()
    gens = [_gen(m) for m in range(0, 40, 10)]
    _seed(s3, _ROOT36, gens)
    _manifest(s3, _ROOT36, gens[-1])
    stray = (_BUCKET, f"{_ROOT36}{gens[0]}x/keep.json.gz")
    s3.objects[stray] = b"x"
    lifecycle_cache.prune(36, s3_client=s3)
    assert stray in s3.objects
    assert gens[0] not in _left(s3, _ROOT36)


# --------------------------------------------------------------------------- #
# 3. Bounded, paged, never raises
# --------------------------------------------------------------------------- #
def test_one_prune_removes_at_most_the_per_run_cap_oldest_first(env):
    s3 = FakeS3()
    n = lifecycle_cache.PRUNE_MAX_GENERATIONS + 10 + lifecycle_cache.PRUNE_KEEP_OLDER + 1
    gens = [_gen(m) for m in range(n)]
    _seed(s3, _ROOT36, gens, objects_per_gen=1)
    _manifest(s3, _ROOT36, gens[-1])
    assert lifecycle_cache.prune(36, s3_client=s3) == lifecycle_cache.PRUNE_MAX_GENERATIONS
    assert _left(s3, _ROOT36) == gens[lifecycle_cache.PRUNE_MAX_GENERATIONS:]
    assert lifecycle_cache.prune(36, s3_client=s3) == 10
    assert _left(s3, _ROOT36) == gens[-3:]


def test_listings_are_paged(env):
    s3 = FakeS3()
    s3.page_size = 3
    gens = [_gen(m) for m in range(0, 90, 10)]   # 9 generations, 4 objects each
    _seed(s3, _ROOT36, gens, objects_per_gen=4)
    _manifest(s3, _ROOT36, gens[-1])
    assert lifecycle_cache.prune(36, s3_client=s3) == 6
    assert _left(s3, _ROOT36) == gens[-3:]
    assert not any(k.startswith(f"{_ROOT36}{g}/") for _, k in s3.objects for g in gens[:6])


def test_delete_calls_carry_at_most_1000_keys(env):
    s3 = FakeS3()
    gens = [_gen(m) for m in range(0, 40, 10)]
    _seed(s3, _ROOT36, gens[:1], objects_per_gen=2500)
    _seed(s3, _ROOT36, gens[1:], objects_per_gen=1)
    _manifest(s3, _ROOT36, gens[-1])
    assert lifecycle_cache.prune(36, s3_client=s3) == 1   # FakeS3 asserts <= 1000 per call
    assert _left(s3, _ROOT36) == gens[1:]


@pytest.mark.parametrize("failure", ["list", "delete", "delete-errors"])
def test_a_failing_prune_never_raises_and_logs_only_the_type(env, failure, caplog):
    s3 = FakeS3()
    gens = [_gen(m) for m in range(0, 80, 10)]
    _seed(s3, _ROOT36, gens)
    _manifest(s3, _ROOT36, gens[-1])
    secret = f"s3://{_BUCKET}/{_ROOT36}secret-key"
    if failure == "list":
        s3.list_objects_v2 = lambda **_k: (_ for _ in ()).throw(PermissionError(secret))
    elif failure == "delete":
        s3.fail_delete = PermissionError(secret)
    else:
        s3.delete_objects = lambda **_k: {"Errors": [{"Key": secret, "Code": "AccessDenied"}]}
    with caplog.at_level(logging.WARNING):
        assert lifecycle_cache.prune(36, s3_client=s3) == 0
    assert secret not in caplog.text
    assert "views prune failed" in caplog.text
    assert gens[-1] in _left(s3, _ROOT36)
    if failure == "delete-errors":
        assert "codes=AccessDenied" in caplog.text


def test_only_well_formed_s3_error_codes_reach_the_log(env, caplog):
    s3 = FakeS3()
    gens = [_gen(m) for m in range(0, 40, 10)]
    _seed(s3, _ROOT36, gens)
    _manifest(s3, _ROOT36, gens[-1])
    leak = "s3://bucket/key-name"
    s3.delete_objects = lambda **_k: {"Errors": [{"Code": leak}, {"Code": "SlowDown"}, {"Key": leak}]}
    with caplog.at_level(logging.WARNING):
        lifecycle_cache.prune(36, s3_client=s3)
    assert "codes=SlowDown" in caplog.text
    assert leak not in caplog.text


# --------------------------------------------------------------------------- #
# 4. The refresh prunes after a success only, and requests still work
# --------------------------------------------------------------------------- #
def _rows(vid="VEH-A", fleet="flt-a"):
    return [
        {"vehicleId": vid, "vin": f"VIN-{vid}", "fleetId": fleet, "yearMonth": m,
         "maintenanceCost": 100.0 + i, "fuelCost": 10.0, "totalMiles": 1000.0,
         "provenance": "simulated", "make": "Meridian"}
        for i, m in enumerate(("2025-10", "2025-11", "2025-12"))
    ]


def test_successive_refreshes_keep_three_generations_per_window_and_serve_the_newest(env):
    s3 = FakeS3()
    for i in range(6):
        out = publish_views(s3, _rows(), [], computed_at=_NOW + datetime.timedelta(minutes=10 * i))
    assert out["generationsPruned"] == 2   # one per window (lifecycle w36 + CPM w12)
    # lifecycle/series root
    left36 = s3.generations(36)
    assert len(left36) == 3
    assert left36[-1] == s3.manifest(36)["generation"]
    # CPM cost root
    left12 = s3.cost_generations(12)
    assert len(left12) == 3
    assert left12[-1] == s3.cost_manifest(12)["generation"]
    with (
        patch.object(lifecycle_cache, "_client", lambda _c: s3),
        patch.object(lifecycle_cache, "utcnow", lambda: _NOW + datetime.timedelta(minutes=51)),
    ):
        resp = index.handler({
            "httpMethod": "GET", "resource": "/api/v1/fleet-intelligence/lifecycle",
            "queryStringParameters": {"fleetId": "flt-a"}, "pathParameters": None,
        }, None)
    assert resp["statusCode"] == 200, resp["body"]
    assert {r["vehicleId"] for r in json.loads(resp["body"])["rows"]} == {"VEH-A"}


def test_a_failed_refresh_prunes_nothing(env):
    s3 = FakeS3()
    for i in range(5):
        publish_views(s3, _rows(), [], computed_at=_NOW + datetime.timedelta(minutes=10 * i))
    before36 = s3.generations(36)
    before12 = s3.cost_generations(12)
    s3.deletes.clear()
    with pytest.raises(ConnectionError):
        publish_views(s3, _rows(), [], computed_at=_NOW + datetime.timedelta(minutes=60),
                      read_failure=ConnectionError("a third read failed"))
    assert s3.deletes == []
    # Both windows still published what they had, but nothing was pruned.
    assert len(s3.generations(36)) == len(before36) + 1
    assert len(s3.cost_generations(12)) == len(before12) + 1


def test_the_refresh_prunes_every_window_it_published(env, monkeypatch):
    """G6-D2: lifecycle prune uses views_root; CPM prune uses cost_views_root."""
    prune_calls: list[dict] = []

    def _fake_prune(w, **kw):
        prune_calls.append({"window": w, "root": kw.get("root")})
        return 0

    monkeypatch.setattr(lifecycle_cache, "prune", _fake_prune)
    publish_views(FakeS3(), _rows(), [], computed_at=_NOW)
    windows = sorted(c["window"] for c in prune_calls)
    assert windows == [12, 36]
    # Lifecycle prune has no root override; CPM prune uses cost_views_root.
    cpm_prune = next(c for c in prune_calls if c["window"] == 12)
    life_prune = next(c for c in prune_calls if c["window"] == 36)
    assert cpm_prune["root"] == lifecycle_cache.cost_views_root(12)
    assert life_prune["root"] is None  # uses the default views_root


def test_with_equal_windows_both_manifests_are_pruned(env, monkeypatch):
    """G6-D2: equal windows always have separate roots; both get pruned."""
    monkeypatch.setenv("FI_WINDOW_MONTHS", "36")
    prune_calls: list[dict] = []

    def _fake_prune(w, **kw):
        prune_calls.append({"window": w, "root": kw.get("root")})
        return 0

    monkeypatch.setattr(lifecycle_cache, "prune", _fake_prune)
    publish_views(FakeS3(), _rows(), [], computed_at=_NOW)
    windows = sorted(c["window"] for c in prune_calls)
    assert windows == [36, 36], f"Expected two w36 prune calls; got {windows}"
    roots = {str(c["root"]) for c in prune_calls}
    assert len(roots) == 2, f"The two prune calls must use different roots; got {roots}"


def test_refresh_log_line_reports_generations_pruned(env, caplog):
    from services.fleet_intelligence import cost_views as _cost_views
    from services.fleet_intelligence.tests._views import FakeVehiclesDDB
    import re

    s3 = FakeS3()
    for i in range(4):
        publish_views(s3, _rows(), [], computed_at=_NOW + datetime.timedelta(minutes=10 * i))
    import boto3 as _real_boto3

    rows = {"lifecycle": _rows(), "tire": []}
    with (
        patch.object(index, "_read_portal_rows", lambda **_kw: (rows, None)),
        patch.object(lifecycle_cache, "_client", lambda _c: s3),
        patch.object(lifecycle_cache, "utcnow", lambda: _NOW + datetime.timedelta(minutes=40)),
        patch.object(_cost_views, "_utcnow", lambda: _NOW + datetime.timedelta(minutes=40)),
        patch.object(_real_boto3, "resource", lambda *_a, **_k: FakeVehiclesDDB()),
        caplog.at_level(logging.INFO),
    ):
        index.handler({"fleetIntelligenceTask": "refresh-lifecycle-cache"}, None)
    match = re.search(r"generationsPruned=(\d+)", caplog.text)
    assert match and int(match.group(1)) == 2, (
        f"refresh must prune exactly 2 generations (1 per window); got: {caplog.text}"
    )
