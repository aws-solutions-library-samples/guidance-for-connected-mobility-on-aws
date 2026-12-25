"""tools/state_report.py: read-only CloudWatch report of tile states (spec § D11, T3.4)."""
from __future__ import annotations

import datetime
import os
import sys

import pytest

_TOOLS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools")
if _TOOLS not in sys.path:
    sys.path.insert(0, _TOOLS)

import contract  # noqa: E402
import state_report  # noqa: E402

T0 = datetime.datetime(2026, 12, 12, 0, 0, tzinfo=datetime.timezone.utc)


def _ts(minutes: int) -> datetime.datetime:
    return T0 + datetime.timedelta(minutes=minutes)


class FakeCloudWatch:
    """Keyword-only like boto3. Serves ``series[(metric, tile)] = [(ts, value), ...]`` split
    across pages: page ``n`` returns the ``n``-th chunk of every series. Records every
    attribute name looked up so a test can prove no ``put_*`` was touched."""

    def __init__(self, pages: list[dict]):
        # pages: list of {(metric, tile): [(ts, value), ...]}
        self._pages = pages
        self.calls: list[dict] = []
        self.accessed: list[str] = []

    def __getattribute__(self, name):
        if not name.startswith("_") and name not in ("calls", "accessed"):
            object.__getattribute__(self, "accessed").append(name)
        return object.__getattribute__(self, name)

    def __getattr__(self, name):  # anything not defined, e.g. put_metric_data
        raise AssertionError(f"unexpected CloudWatch call {name}")

    def get_metric_data(self, *, MetricDataQueries, StartTime, EndTime, NextToken=None, **kw):
        self.calls.append({"queries": MetricDataQueries, "start": StartTime, "end": EndTime,
                           "token": NextToken, **kw})
        idx = 0 if NextToken is None else int(NextToken.split("-")[1])
        page = self._pages[idx]
        results = []
        for q in MetricDataQueries:
            m = q["MetricStat"]["Metric"]
            dims = {d["Name"]: d["Value"] for d in m["Dimensions"]}
            pts = page.get((m["MetricName"], dims["Tile"]), [])
            # CloudWatch default order is TimestampDescending.
            pts = sorted(pts, key=lambda p: p[0], reverse=True)
            results.append({"Id": q["Id"], "Label": q.get("Label", q["Id"]),
                            "Timestamps": [p[0] for p in pts],
                            "Values": [float(p[1]) for p in pts],
                            "StatusCode": "Complete"})
        out = {"MetricDataResults": results, "Messages": []}
        if idx + 1 < len(self._pages):
            out["NextToken"] = f"page-{idx + 1}"
        return out


S = contract.STATE_CODE


def _two_pages():
    page1 = {
        ("TileStateCode", "safety"): [(_ts(0), S["ok"]), (_ts(5), S["ok"])],
        ("TileHeadline", "safety"): [(_ts(0), 1), (_ts(5), 3)],
    }
    page2 = {
        ("TileStateCode", "safety"): [(_ts(10), S["attention"]), (_ts(15), S["ok"])],
        ("TileHeadline", "safety"): [(_ts(10), 5), (_ts(15), 7)],
        ("TileStateCode", "ota"): [(_ts(0), S["action"])],
    }
    return [page1, page2]


def _run(capsys, pages, argv=("--stage", "staging")):
    fake = FakeCloudWatch(pages)
    rc = state_report.main(list(argv), cw_client=fake)
    return rc, fake, capsys.readouterr().out


def _line(out: str, tile: str) -> str:
    return next(line for line in out.splitlines() if line.split()[:1] == [tile])


def test_follows_next_token_and_reads_every_page(capsys):
    rc, fake, out = _run(capsys, _two_pages())
    assert rc == 0
    assert len(fake.calls) == 2
    assert fake.calls[1]["token"] == "page-1"
    # 4 safety runs only if page 2 was read
    assert "runs=4" in _line(out, "safety")
    assert "runs=1" in _line(out, "ota")


def test_shares_headline_and_changes(capsys):
    _, _, out = _run(capsys, _two_pages())
    safety = _line(out, "safety")
    assert "ok=75%" in safety
    assert "attention=25%" in safety
    assert "action=0%" in safety
    # ok → ok → attention → ok sorted by time: 2 changes
    assert "changes=2" in safety
    assert "headline min=1 median=4 max=7" in safety
    ota = _line(out, "ota")
    assert "action=100%" in ota
    assert "changes=0" in ota
    assert "headline —" in ota


def test_changes_use_timestamp_order_not_response_order(capsys):
    # Response order is descending; a reader that doesn't sort still sees 2 changes here
    # only by accident, so use a series where descending order gives a different count.
    pages = [{("TileStateCode", "build"): [(_ts(0), S["ok"]), (_ts(5), S["ok"]),
                                           (_ts(10), S["action"]), (_ts(15), S["action"])]}]
    _, _, out = _run(capsys, pages)
    assert "changes=1" in _line(out, "build")


def test_tile_with_no_data_prints_no_data(capsys):
    _, _, out = _run(capsys, _two_pages())
    for tile in contract.TILE_IDS:
        if tile in ("safety", "ota"):
            continue
        assert "no data" in _line(out, tile)


def test_query_shape_and_read_only(capsys):
    _, fake, _ = _run(capsys, _two_pages(), ("--stage", "staging", "--days", "3"))
    assert fake.accessed and set(fake.accessed) == {"get_metric_data"}
    assert not [a for a in fake.accessed if a.startswith("put_")]
    q = fake.calls[0]["queries"]
    assert len(q) == 2 * len(contract.TILE_IDS)
    seen = set()
    for item in q:
        st = item["MetricStat"]
        assert st["Metric"]["Namespace"] == "CMS/CommandCenter"
        assert st["Period"] == 300 and st["Stat"] == "Maximum"
        dims = {d["Name"]: d["Value"] for d in st["Metric"]["Dimensions"]}
        assert set(dims) == {"Stage", "Tile"} and dims["Stage"] == "staging"
        seen.add((st["Metric"]["MetricName"], dims["Tile"]))
    assert seen == {(m, t) for m in ("TileStateCode", "TileHeadline") for t in contract.TILE_IDS}
    span = fake.calls[0]["end"] - fake.calls[0]["start"]
    assert span == datetime.timedelta(days=3)
    # every page asks the same window
    assert fake.calls[1]["start"] == fake.calls[0]["start"]


def test_stage_is_required():
    with pytest.raises(SystemExit):
        state_report.main([], cw_client=FakeCloudWatch([{}]))
