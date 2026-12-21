"""Registry shape and publish-guard hygiene (spec 2026-12-11-command-center § D2, figures.md § Links)."""
from __future__ import annotations

import os
import re

import yaml

import contract
import registry

_PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO = os.path.abspath(os.path.join(_PKG, "..", ".."))
PROVIDERS_DIR = os.path.join(_PKG, "providers")
SCAN_CONFIG = os.path.join(_REPO, ".publish-secrets-scan.yml")


def test_exactly_the_ten_ids_in_order():
    assert tuple(registry.PROVIDERS) == contract.TILE_IDS
    assert len(registry.PROVIDERS) == 10
    for tid, mod in registry.PROVIDERS.items():
        assert callable(mod.read), tid


def test_links_per_figures_doc():
    assert tuple(registry.LINKS) == contract.TILE_IDS
    assert registry.LINKS["safety"] == {"path": "/data-model/critical-events?window=24h&status=all", "app": "cs"}
    assert registry.LINKS["connectivity"] == {"path": "/vehicles?connection=silent_24h", "app": "cs"}
    assert registry.LINKS["data_collection"] == {
        "path": "/data-model/data-collection-campaigns?health=behind", "app": "cs"}
    assert registry.LINKS["quality"] == {
        "path": "/diagnostics/quality-signals?minRise={attention.min_rise_ratio}"
                "&minAffected={attention.min_vehicles_affected_30d}", "app": "cs"}
    # T5.1: the Rollout Monitor reads the OTA tables on main (SDV D19).
    assert registry.LINKS["ota"] == {"path": "/software/rollout", "app": "cs"}
    for tid in ("recall", "warranty", "service", "build", "order"):
        assert registry.LINKS[tid] is None, tid
    assert registry.MANAGED_IN == {"recall": "Managed in Fleet Intelligence",
                                   "warranty": "Managed in Fleet Intelligence"}
    for link in registry.LINKS.values():
        if link:
            assert link["app"] in contract.LINK_APPS


def _guard():
    """Patterns and strings from the publish guard, read at test time.

    ``forbidden_patterns`` includes the codename guard added in commit dc5ea9db2 (that commit
    touched only this file), so reading the file covers it without restating it here.
    """
    with open(SCAN_CONFIG, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    patterns = [re.compile(v["regex"], re.IGNORECASE) for v in (cfg.get("forbidden_patterns") or {}).values()]
    strings = list(cfg.get("forbidden_strings") or [])
    assert patterns and strings, "publish guard config not parsed"
    return patterns, strings


def test_no_provider_file_or_link_path_matches_the_publish_guard():
    patterns, strings = _guard()
    names = [n for n in os.listdir(PROVIDERS_DIR) if n.endswith(".py")]
    assert len(names) >= 9
    subjects = names + [link["path"] for link in registry.LINKS.values() if link]
    for subject in subjects:
        for p in patterns:
            assert not p.search(subject), (subject, p.pattern)
        for s in strings:
            assert s not in subject, (subject, s)


def test_quality_link_rendered_from_the_thresholds_document(thresholds_doc):
    """The list opens filtered by the same rule the headline counts (review cycle 1, W2)."""
    import thresholds
    doc = thresholds.load(thresholds_doc)
    rule = doc["tiles"]["quality"]
    now = contract.utcnow()
    tile = thresholds.render("quality", None, rule, registry.LINKS["quality"], now, None)
    assert tile["link"]["path"] == "/diagnostics/quality-signals?minRise=2&minAffected=10"
    changed = dict(rule, attention=dict(rule["attention"], min_vehicles_affected_30d=12))
    tile = thresholds.render("quality", None, changed, registry.LINKS["quality"], now, None)
    assert tile["link"]["path"].endswith("&minAffected=12")


def test_every_registry_link_renders_from_the_thresholds_document(thresholds_doc):
    """A bad placeholder in a link would 500 the route; fail here instead (review cycle 2)."""
    import thresholds
    doc = thresholds.load(thresholds_doc)
    for tid in contract.TILE_IDS:
        link = registry.LINKS[tid]
        tile = thresholds.render(tid, None, doc["tiles"][tid], link, contract.utcnow(), None)
        assert "{" not in tile["link"]["path"], (tid, tile["link"])
