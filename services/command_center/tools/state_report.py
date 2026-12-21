"""Report Command Center tile states from CloudWatch (spec 2026-12-11-command-center § D11, T3.4).

Reads the per-tile EMF metrics the refresher emits (``refresh._emit``): namespace
``CMS/CommandCenter``, metrics ``TileStateCode`` and ``TileHeadline``, dimensions
``Stage`` + ``Tile``. Prints, per tile, the run count, the share of runs in each state,
headline min/median/max, and how many times the state changed between consecutive
datapoints. Read-only: the only AWS call is ``cloudwatch.get_metric_data``.

    python services/command_center/tools/state_report.py --stage staging [--days 7] [--region us-west-2]
"""
from __future__ import annotations

import argparse
import datetime
import os
import statistics
import sys
from typing import Any

_PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PKG not in sys.path:
    sys.path.insert(0, _PKG)

import contract  # noqa: E402

NAMESPACE = "CMS/CommandCenter"
METRICS = ("TileStateCode", "TileHeadline")
PERIOD_S = 300
STAT = "Maximum"
REPORT_STATES = ("ok", "attention", "action", "unavailable", "not_connected")
_CODE_TO_STATE = {code: state for state, code in contract.STATE_CODE.items()}


def _query_id(metric: str, index: int) -> str:
    # Ids must start with a lowercase letter.
    return f"{'s' if metric == 'TileStateCode' else 'h'}{index}"


def build_queries(stage: str) -> tuple[list[dict], dict[str, tuple[str, str]]]:
    queries, by_id = [], {}
    for i, tile in enumerate(contract.TILE_IDS):
        for metric in METRICS:
            qid = _query_id(metric, i)
            by_id[qid] = (metric, tile)
            queries.append({
                "Id": qid,
                "MetricStat": {
                    "Metric": {"Namespace": NAMESPACE, "MetricName": metric,
                               "Dimensions": [{"Name": "Stage", "Value": stage},
                                              {"Name": "Tile", "Value": tile}]},
                    "Period": PERIOD_S,
                    "Stat": STAT,
                },
                "ReturnData": True,
            })
    return queries, by_id


def fetch(cw: Any, stage: str, start: datetime.datetime, end: datetime.datetime
          ) -> dict[tuple[str, str], list[tuple[datetime.datetime, float]]]:
    """All datapoints per (metric, tile), following ``NextToken`` until absent."""
    queries, by_id = build_queries(stage)
    series: dict[tuple[str, str], list] = {key: [] for key in by_id.values()}
    token = None
    while True:
        kwargs: dict[str, Any] = {"MetricDataQueries": queries, "StartTime": start, "EndTime": end}
        if token:
            kwargs["NextToken"] = token
        resp = cw.get_metric_data(**kwargs)
        for result in resp.get("MetricDataResults", []):
            key = by_id.get(result.get("Id"))
            if key is None:
                continue
            series[key].extend(zip(result.get("Timestamps", []), result.get("Values", [])))
        token = resp.get("NextToken")
        if not token:
            break
    for key in series:
        series[key].sort(key=lambda p: p[0])
    return series


def _fmt(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else f"{v:.2f}"


def tile_line(tile: str, states: list[tuple[Any, float]], headlines: list[tuple[Any, float]]) -> str:
    if not states:
        return f"{tile:<16} no data"
    codes = [int(v) for _, v in states]
    runs = len(codes)
    shares = " ".join(
        f"{s}={round(100 * sum(1 for c in codes if _CODE_TO_STATE.get(c) == s) / runs)}%"
        for s in REPORT_STATES)
    changes = sum(1 for a, b in zip(codes, codes[1:]) if a != b)
    values = [v for _, v in headlines]
    if values:
        head = (f"headline min={_fmt(min(values))} median={_fmt(statistics.median(values))} "
                f"max={_fmt(max(values))}")
    else:
        head = "headline —"
    return f"{tile:<16} runs={runs} {shares} {head} changes={changes}"


def main(argv: list[str] | None = None, cw_client: Any = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stage", required=True)
    parser.add_argument("--region", default="us-west-2")
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args(argv)
    if args.days <= 0:
        parser.error("--days must be positive")

    if cw_client is None:
        import boto3
        cw_client = boto3.client("cloudwatch", region_name=args.region)

    end = contract.utcnow().replace(microsecond=0)
    start = end - datetime.timedelta(days=args.days)
    series = fetch(cw_client, args.stage, start, end)

    print(f"Command Center tile states, stage={args.stage}, {contract.iso(start)} → {contract.iso(end)}")
    for tile in contract.TILE_IDS:
        print(tile_line(tile, series[("TileStateCode", tile)], series[("TileHeadline", tile)]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
