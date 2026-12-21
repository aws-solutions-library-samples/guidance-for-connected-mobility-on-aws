"""Population vehicles list: per-row ``connection`` and the ``?connection=`` filter.

Spec: .kiro/specs/2026-12-11-command-center/spec.md § D7 (answer 1). The values use the same
rules as ``services/command_center/providers/connectivity.py`` so the Command Center's
Connectivity headline equals the filtered list's total (the parity test below).
"""
from __future__ import annotations

import datetime
import filecmp
import json
import pathlib
import sys
from unittest.mock import patch

import pytest

from services.fleet_intelligence import vehicle_record as vr

_REPO = pathlib.Path(__file__).resolve().parents[3]
_FI_COPY = _REPO / "services" / "fleet_intelligence" / "connection_status.py"
_MAIN_API = _REPO / "modules" / "cms_ui" / "source" / "handlers" / "main_api" / "connection_status.py"

_NOW_MS = 1_700_000_000_000
_DAY_S = 86400
_30D_S = 2592000
_FID = "flt-a"


def _row(vin: str, **kw) -> dict:
    return {"vin": vin, "vehicleId": "VEH-" + vin[-3:], "fleetId": _FID, "make": "Meridian",
            "model": "Azimuth", "year": 2024, "dataSource": "vehicle-telemetry", **kw}


def _ago(seconds: int) -> int:
    return _NOW_MS - seconds * 1000


def _list(rows: list[dict], qs: dict | None = None) -> tuple[int, dict]:
    with patch.object(vr, "scan_vehicles", return_value=rows), \
         patch.object(vr, "read_fleet_type", return_value="rental"), \
         patch.object(vr, "_now_ms", return_value=_NOW_MS):
        resp = vr.handle_list(qs or {})
    return resp["statusCode"], json.loads(resp["body"])


_CASES = [
    ("MRDCONN0000000001", {}, "never"),
    ("MRDCONN0000000002", {"connectionStatus": "connected", "lastSeenAt": _ago(10)}, "connected"),
    ("MRDCONN0000000003", {"connectionStatus": "connected", "lastSeenAt": _ago(200)}, "offline"),
    ("MRDCONN0000000004", {"connectionStatus": "disconnected", "lastSeenAt": _ago(_DAY_S)}, "offline"),
    ("MRDCONN0000000005", {"connectionStatus": "disconnected", "lastSeenAt": _ago(_DAY_S + 1)}, "silent_24h"),
    ("MRDCONN0000000006", {"connectionStatus": "disconnected", "lastSeenAt": _ago(_30D_S)}, "silent_24h"),
    ("MRDCONN0000000007", {"connectionStatus": "disconnected", "lastSeenAt": _ago(_30D_S + 1)}, "offline"),
    ("MRDCONN0000000008", {"oem_source": "oem1", "connectionStatus": "connected",
                           "lastSeenAt": _ago(10), "dataSource": "cloud-oem1"}, "offline"),
    ("MRDCONN0000000009", {"lastConnectedAt": _ago(_DAY_S + 5)}, "silent_24h"),
    # IoT-lifecycle row (spec 2026-12-10-one-cloud-connection-per-car D7): no 180 s demotion while the
    # lifecycle processor is the last writer (prompt 203, landing review cycle 2).
    ("MRDCONN000000000A", {"connectionStatus": "connected", "lastSeenAt": datetime.datetime.fromtimestamp(
        _ago(600) / 1000, tz=datetime.timezone.utc).isoformat(), "connectionSource": "iot-lifecycle",
        "lifecycleEventMs": _ago(600)}, "connected"),
]


@pytest.mark.parametrize("vin,extra,expected", _CASES, ids=[c[2] + "-" + c[0][-1] for c in _CASES])
def test_connection_value_per_row(vin, extra, expected):
    status, body = _list([_row(vin, **extra)])
    assert status == 200
    assert [r["connection"] for r in body["data"]] == [expected]


def test_every_row_carries_connection():
    rows = [_row(v, **e) for v, e, _ in _CASES]
    status, body = _list(rows)
    assert status == 200
    assert {r["vin"]: r["connection"] for r in body["data"]} == {v: x for v, _, x in _CASES}


@pytest.mark.parametrize("value", ["connected", "offline", "silent_24h", "never"])
def test_filter_keeps_only_matching_rows(value):
    rows = [_row(v, **e) for v, e, _ in _CASES]
    status, body = _list(rows, {"connection": value})
    assert status == 200
    want = sorted(v for v, _, x in _CASES if x == value)
    assert [r["vin"] for r in body["data"]] == want
    assert body["total"] == len(want)


def test_filter_applies_before_paging():
    silent = [_row(f"MRDSIL000000000{i}", connectionStatus="disconnected", lastSeenAt=_ago(2 * _DAY_S))
              for i in range(1, 4)]
    connected = [_row(f"MRDCON000000000{i}", connectionStatus="connected", lastSeenAt=_ago(5))
                 for i in range(1, 3)]
    rows = connected + silent
    status, p1 = _list(rows, {"connection": "silent_24h", "limit": "1"})
    assert status == 200
    assert p1["total"] == 3
    assert [r["vin"] for r in p1["data"]] == ["MRDSIL0000000001"]
    assert p1["nextPageToken"]
    seen = [r["vin"] for r in p1["data"]]
    token = p1["nextPageToken"]
    while token:
        status, page = _list(rows, {"connection": "silent_24h", "limit": "1", "pageToken": token})
        assert status == 200 and page["total"] == 3
        seen += [r["vin"] for r in page["data"]]
        token = page["nextPageToken"]
    assert seen == [r["vin"] for r in silent]


def test_no_filter_returns_every_row():
    rows = [_row(v, **e) for v, e, _ in _CASES]
    _, body = _list(rows)
    assert body["total"] == len(_CASES)


@pytest.mark.parametrize("value", ["bogus", "CONNECTED", "silent", "never "])
def test_invalid_connection_is_400(value):
    status, body = _list([_row("MRDCONN0000000001")], {"connection": value})
    assert status == 400
    assert body == {"error": "Invalid connection"}


def test_scan_projects_resolver_fields():
    class _T:
        def __init__(self):
            self.kw = None

        def scan(self, **kw):
            self.kw = kw
            return {"Items": []}

    t = _T()
    from services.fleet_intelligence import index as ix
    with patch.dict("os.environ", {"VEHICLES_TABLE_NAME": "vt"}), patch.object(ix, "_table", return_value=t):
        assert vr.scan_vehicles() == []
    fields = {f.strip() for f in t.kw["ProjectionExpression"].split(",")}
    names = t.kw.get("ExpressionAttributeNames", {})
    resolved = {names.get(f, f) for f in fields}
    assert {"connectionStatus", "lastSeenAt", "lastConnectedAt", "lastConnected", "oem_source",
            "connectionSource", "lifecycleEventMs"} <= resolved


def test_fi_copy_is_byte_equal_to_main_api():
    assert _FI_COPY.exists()
    assert filecmp.cmp(_FI_COPY, _MAIN_API, shallow=False)


# ---------------------------------------------------------------------------
# Parity with the Command Center Connectivity tile
# ---------------------------------------------------------------------------

@pytest.fixture
def connectivity_mod():
    """Import services/command_center/providers/connectivity flat, then restore sys.path/modules."""
    cc = _REPO / "services" / "command_center"
    paths = [str(cc / "_shared"), str(cc), str(cc / "tests")]
    saved_path = list(sys.path)
    saved_mods = set(sys.modules)
    for p in paths:
        sys.path.insert(0, p)
    try:
        import fakes  # noqa: PLC0415
        from providers import Clients, connectivity  # noqa: PLC0415
        yield connectivity, Clients, fakes
    finally:
        sys.path[:] = saved_path
        for name in set(sys.modules) - saved_mods:
            del sys.modules[name]


def test_parity_silent_24h_equals_filtered_total(connectivity_mod):
    connectivity, Clients, fakes = connectivity_mod
    rows = [_row(v, **e) for v, e, _ in _CASES]
    rows += [_row(f"MRDPAR000000000{i}", connectionStatus="disconnected",
                  lastSeenAt=_ago(_DAY_S * (i + 1))) for i in range(1, 5)]
    rows += [_row("MRDPAR0000000009", lastConnected=datetime.datetime.fromtimestamp(
        _ago(3 * _DAY_S) / 1000, tz=datetime.timezone.utc).isoformat())]
    silent = {"connectionStatus": "disconnected", "lastSeenAt": _ago(2 * _DAY_S)}
    # Rows the list drops or collapses; the tile must count them the same way.
    rows += [_row("MRDEDG0000000001", fleetId=None, **silent)]          # fleetless, silent
    rows += [_row("MRDEDG0000000002", fleetId="", **silent)]            # empty fleet, silent
    rows += [_row("MRDEDG0000000003", connectionStatus="connected", lastSeenAt=_ago(5)),
             _row("MRDEDG0000000003", **silent)]                         # duplicate: first row connected
    rows += [_row("MRDEDG0000000004", **silent),
             _row("MRDEDG0000000004", connectionStatus="connected", lastSeenAt=_ago(5))]  # first silent: 1
    rows += [_row("MRDEDG0000000005", fleetId=None, **silent),
             _row("MRDEDG0000000005", **silent)]                         # first row fleetless: not listed
    rows += [{**_row("MRDEDG0000000006", **silent), "vin": None},
             {k: v for k, v in _row("MRDEDG0000000007", **silent).items() if k != "vin"}]  # no vin
    now = datetime.datetime.fromtimestamp(_NOW_MS / 1000, tz=datetime.timezone.utc)
    ddb = fakes.FakeDynamoResource({"vt": fakes.FakeTable("vt", pages=[rows])})
    figures = connectivity.read({"VEHICLES_TABLE_NAME": "vt"}, Clients(ddb=ddb, s3=None), now)
    headline = figures["all"]["counts"]["silent_24h"]

    status, body = _list(rows, {"connection": "silent_24h"})
    assert status == 200
    assert headline == body["total"]
    assert headline == 3 + 4 + 1 + 1  # anti-vacuity: the fake table has silent cars (EDG4 is the +1)
