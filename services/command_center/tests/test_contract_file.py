"""Cross-contract file: a real ``api.handler`` body the CS portal client test reads.

The portal's client validator and this route are written in two languages; a shape drift
between them (review cycle 1, C1: a string supporting value rejected by the client) shows
only when one side reads the other's output. This test renders a full response through the
real handler and keeps it in
``modules/connected_services_ui/src/api/__fixtures__/command-center-contract.json``;
``commandCenterClient.test.ts`` feeds that file through ``fetchCommandCenter``. The view does
not import it (``importGraph.test.ts``).

Regenerate after a deliberate contract change:
    UPDATE_COMMAND_CENTER_CONTRACT=1 python -m pytest services/command_center/tests/test_contract_file.py
"""
from __future__ import annotations

import json
import os

import contract
from conftest import _REPO
from test_route import DDB, STAMP, all_tiles, call, env, event, seed  # noqa: F401  (env is a fixture)

CONTRACT_PATH = os.path.join(_REPO, "modules", "connected_services_ui", "src", "api", "__fixtures__",
                             "command-center-contract.json")


def _figures():
    quality = contract.figures_ok(
        "quality", source={"kind": "s3_cache", "ref": "fleet-intelligence/_cache/quality-signals-v1.json",
                           "owner": "Fleet Intelligence"},
        computed_at=STAMP, rows=[{"rise": 3.4, "affected": 31, "family": "P0A"},
                                 {"rise": 2.1, "affected": 12, "family": "U01"}])
    failed = contract.figures_failed("recall", source=DDB, error="read_failed")
    return all_tiles(quality=quality, recall=failed)


def _body(env):  # noqa: F811
    seed(env[0], {"all": _figures()})
    resp, body = call(event("connected-services"))
    assert resp["statusCode"] == 200
    return body


def test_contract_file_matches_the_handler(env):  # noqa: F811
    body = _body(env)
    text = json.dumps(body, indent=2, sort_keys=True) + "\n"
    if os.environ.get("UPDATE_COMMAND_CENTER_CONTRACT") == "1":
        with open(CONTRACT_PATH, "w", encoding="utf-8") as fh:
            fh.write(text)
    with open(CONTRACT_PATH, encoding="utf-8") as fh:
        assert fh.read() == text, "re-run with UPDATE_COMMAND_CENTER_CONTRACT=1 after a deliberate change"


def test_contract_file_covers_the_shapes_the_client_must_accept(env):  # noqa: F811
    tiles = {t["id"]: t for t in _body(env)["tiles"]}
    assert len(tiles) == 10
    assert {"ok", "action", "unavailable", "not_connected"} <= {t["state"] for t in tiles.values()}
    assert any(isinstance(s["value"], str) for s in tiles["quality"]["supporting"])
    assert tiles["recall"]["state"] == "unavailable" and tiles["recall"]["headline"]["value"] is None
    assert tiles["recall"]["managed_in"] == "Managed in Fleet Intelligence"
