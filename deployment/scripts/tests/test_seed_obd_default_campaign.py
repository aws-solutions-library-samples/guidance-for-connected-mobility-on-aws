"""seed_decoder_and_campaign: the default OBD campaign template (spec 2026-12-07-vss-6-1-signal-alignment
§ D9 "Default campaign"; task D1.4).

Two rows in ``cms-<stage>-campaigns``, one per powertrain group (review g3d1 W3):
``cms-fleet-telemetry-obd-heartbeat`` (ICE_GASOLINE, ICE_DIESEL, HYBRID; 12 IDs) and
``cms-fleet-telemetry-obd-heartbeat-ev`` (EV; 6 IDs). A block ID the signal catalog lacks is refused
before any write. They are seeded by ``--obd-templates-only``, which ``make seed-fleetwise-templates``
runs after the edge seeder that adds their IDs (W2).

    deployment/.venv/bin/python -m pytest deployment/scripts/tests/test_seed_obd_default_campaign.py -q
"""
from __future__ import annotations

import importlib
import os
import sys
from unittest.mock import MagicMock

import pytest

_SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_LIB = os.path.join(_SCRIPTS_DIR, "_lib")
for _p in (_SCRIPTS_DIR, _LIB):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import obd_block  # noqa: E402

BLOCK = obd_block.load_block()
NAME = "cms-fleet-telemetry-obd-heartbeat"
NAME_EV = NAME + "-ev"
_REPO = os.path.dirname(os.path.dirname(_SCRIPTS_DIR))
_LAMBDA = os.path.join(_REPO, "services", "data_processing", "lambda")


@pytest.fixture()
def seed_mod():
    """Import seed_decoder_and_campaign with boto3 replaced (no AWS calls)."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(sys.modules, "boto3", MagicMock())
        sys.modules.pop("seed_decoder_and_campaign", None)
        mod = importlib.import_module("seed_decoder_and_campaign")
    yield mod
    sys.modules.pop("seed_decoder_and_campaign", None)


class _Table:
    """A fake DDB Table: put_item records; scan pages through `pages`."""

    def __init__(self, pages=None):
        self.pages = pages or []
        self.puts = []
        self.scans = []

    def put_item(self, Item):
        self.puts.append(Item)

    def scan(self, **kwargs):
        self.scans.append(kwargs)
        return self.pages[len(self.scans) - 1]


def _all_block_ids() -> set[int]:
    return {i for pt in obd_block.POWERTRAINS for i in obd_block.default_campaign_ids(BLOCK, pt)}


def _catalog_pages(ids) -> list[dict]:
    """Two scan pages, so the seed must follow LastEvaluatedKey to see every ID."""
    by_id = {s["signalId"]: s["fullyQualifiedName"] for s in BLOCK["signals"]}
    items = [{"vss_path": by_id.get(i, f"Vehicle.X{i}"), "signal_id": i} for i in sorted(ids)]
    items.append({"vss_path": "Vehicle.Speed", "signal_id": 1})
    half = len(items) // 2
    return [{"Items": items[:half], "LastEvaluatedKey": {"k": "1"}}, {"Items": items[half:]}]


def _wire(seed_mod, monkeypatch, catalog_ids):
    catalog = _Table(pages=_catalog_pages(catalog_ids))
    campaigns = _Table()
    tables = {}

    def table(name):
        tables.setdefault(name, 0)
        return catalog if name.endswith("-signal-catalog") else campaigns

    monkeypatch.setattr(seed_mod, "STAGE", "test")
    monkeypatch.setattr(seed_mod, "dynamodb", MagicMock(Table=table))
    return catalog, campaigns, tables


def test_template_rows_one_per_powertrain_group(seed_mod, monkeypatch):
    catalog, campaigns, tables = _wire(seed_mod, monkeypatch, _all_block_ids())
    seed_mod.seed_obd_default_campaign_templates()

    assert set(tables) == {"cms-test-signal-catalog", "cms-test-campaigns"}
    assert len(catalog.scans) == 2, "every catalog page is read"
    rows = {r["campaignId"]: r for r in campaigns.puts}
    assert list(rows) == [NAME, NAME_EV] and len(campaigns.puts) == 2
    assert BLOCK["defaultCampaign"]["name"] == NAME

    ice_ids = obd_block.default_campaign_ids(BLOCK, "ICE_GASOLINE")
    ev_ids = obd_block.default_campaign_ids(BLOCK, "EV")
    want = {
        NAME: (ice_ids, ["HYBRID", "ICE_DIESEL", "ICE_GASOLINE"]),
        NAME_EV: (ev_ids, ["EV"]),
    }
    assert len(ice_ids) == 12 and len(ev_ids) == 6
    for name, row in rows.items():
        ids, pts = want[name]
        assert row["campaignName"] == name
        assert row["targetArn"] == "template"
        assert row["status"] == "ACTIVE"
        # Same form as EXTRA_TEMPLATES rows (type + periodMs).
        assert row["collectionScheme"] == {"type": "TIME_BASED", "periodMs": 10000}
        assert row["collectionScheme"]["type"] == seed_mod.EXTRA_TEMPLATES[0]["scheme_type"]
        assert row["signalsToCollect"] == ids
        assert all(type(i) is int for i in row["signalsToCollect"])
        assert row["signalCount"] == len(ids)
        assert row["powertrains"] == pts
        assert "signalsByPowertrain" not in row
        assert row["category"] == "telemetry"
        assert row["owner"] == "oem"
        assert "D9" in row["description"]
    # The EV template asks for nothing an EV manifest drops.
    ev_keeps = {s["signalId"] for s in obd_block.signals_for_powertrain(BLOCK, "EV")}
    assert set(rows[NAME_EV]["signalsToCollect"]) <= ev_keeps
    assert 1004 in rows[NAME]["signalsToCollect"] and 1004 not in rows[NAME_EV]["signalsToCollect"]


def test_both_template_names_pass_the_campaign_name_rule():
    sys.path.insert(0, _LAMBDA)
    try:
        sys.modules.pop("campaign_names", None)
        import campaign_names
    finally:
        sys.path.remove(_LAMBDA)
    names = [n for n, _ids, _pts in obd_block.default_campaigns(BLOCK)]
    assert names == [NAME, NAME_EV]
    for n in names:
        assert campaign_names.create_name_error(n, has_event_ref=False) is None
        assert campaign_names.keeps_in_telemetry_table(n)


@pytest.mark.parametrize("dropped", [1004, 1033])  # an ICE-only ID; an ID every powertrain keeps
def test_missing_catalog_id_refuses_before_any_write(seed_mod, monkeypatch, dropped):
    ids = _all_block_ids()
    assert dropped in ids
    _catalog, campaigns, _ = _wire(seed_mod, monkeypatch, ids - {dropped})
    with pytest.raises(RuntimeError, match=rf"not in the signal catalog .*\[{dropped}\]"):
        seed_mod.seed_obd_default_campaign_templates()
    assert campaigns.puts == []


def _main_block() -> str:
    src = open(os.path.join(_SCRIPTS_DIR, "seed_decoder_and_campaign.py"), encoding="utf-8").read()
    return src[src.index("if __name__ == '__main__':"):]


def test_default_main_run_does_not_seed_the_obd_templates():
    main = _main_block()
    flag = main.index("'--obd-templates-only'")
    only_branch, default_run = main[:main.index("_sys.exit(0)")], main[main.index("_sys.exit(0)"):]
    assert flag < len(only_branch)
    assert "seed_obd_default_campaign_templates()" in only_branch
    assert "seed_live_campaign_template()" in default_run
    assert "seed_obd_default_campaign_templates()" not in default_run


def test_obd_templates_only_runs_nothing_else(seed_mod, monkeypatch):
    """``--obd-templates-only`` calls the OBD seed alone, then exits."""
    calls = []
    for fn in ("seed_decoder_manifest", "seed_campaign", "seed_campaigns_table",
               "seed_extra_templates", "seed_live_campaign_template",
               "seed_obd_default_campaign_templates"):
        monkeypatch.setattr(seed_mod, fn, lambda fn=fn: calls.append(fn))
    monkeypatch.setattr(sys, "argv", ["seed_decoder_and_campaign.py", "--obd-templates-only"])
    with pytest.raises(SystemExit) as exc:
        exec(compile(_main_block(), "main", "exec"), {**vars(seed_mod), "__name__": "__main__"})
    assert exc.value.code == 0
    assert calls == ["seed_obd_default_campaign_templates"]


def _recipe(target: str) -> list[str]:
    """The recipe lines of a Makefile target, with backslash continuations joined."""
    lines = open(os.path.join(_REPO, "deployment", "Makefile"), encoding="utf-8").read().splitlines()
    start = next(i for i, l in enumerate(lines) if l.startswith(f"{target}:"))
    out, cur = [], ""
    for line in lines[start + 1:]:
        if not line.startswith("\t"):
            break
        cur += line.strip().rstrip("\\") + " "
        if not line.rstrip().endswith("\\"):
            out.append(cur.strip())
            cur = ""
    return out


def test_make_target_seeds_obd_templates_after_the_edge_seeder():
    cmds = _recipe("seed-fleetwise-templates")
    edge = [i for i, c in enumerate(cmds) if "seed_edge_interface_signals.py" in c and "--apply" in c]
    obd = [i for i, c in enumerate(cmds) if "seed_decoder_and_campaign.py --obd-templates-only" in c]
    default = [i for i, c in enumerate(cmds)
               if "seed_decoder_and_campaign.py" in c and "--obd-templates-only" not in c]
    assert len(edge) == 1 and len(obd) == 1 and len(default) == 1
    assert default[0] < edge[0] < obd[0]
    assert "DEPLOYMENT_STAGE=$(DEPLOYMENT_STAGE)" in cmds[obd[0]] and "AWS_REGION=$(AWS_REGION)" in cmds[obd[0]]
