# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Products catalog API contract test (task 5.A2).

Invokes the real products.handler.products_handler on the bundled products.json.

  UPDATE_DATA_SHARING_CONTRACT=1 pytest ... test_products_contract.py
      → regenerates modules/connected_services_ui/src/api/__fixtures__/products-contract.json

  pytest ... test_products_contract.py
      → asserts the fixture matches handler output.

Killed mutants (applied, broke test, then restored):
  M1: added "extra_field": "value" to a product row in the handler's _project_sheet
      → test_products_contract_file_matches_handler FAILED ✓
      (on-disk lacks extra_field; handler output carries it → diff)
"""
from __future__ import annotations

import difflib
import json
import os
import pathlib
import sys

import pytest

_SUBSCRIPTIONS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _SUBSCRIPTIONS_DIR not in sys.path:
    sys.path.insert(0, _SUBSCRIPTIONS_DIR)

from products.handler import products_handler  # noqa: E402

# ---------------------------------------------------------------------------
# Fixture path
# ---------------------------------------------------------------------------

_FIXTURE_PATH = (
    pathlib.Path(__file__).parents[5]
    / "modules" / "connected_services_ui" / "src"
    / "api" / "__fixtures__" / "products-contract.json"
)

# ---------------------------------------------------------------------------
# Event builder
# ---------------------------------------------------------------------------


def _operator_event() -> dict:
    return {
        "requestContext": {
            "authorizer": {
                "claims": {
                    "sub": "operator-contract-test",
                    "cognito:groups": "connected-services",
                    "aud": "cs-portal-test-client",
                    "token_use": "id",
                }
            }
        }
    }


# ---------------------------------------------------------------------------
# Build contract
# ---------------------------------------------------------------------------


def _build_contract() -> dict:
    resp = products_handler(_operator_event(), None)
    return {
        "products": {
            "status": resp["statusCode"],
            "body": json.loads(resp["body"]),
        }
    }


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------


def test_products_contract_file_matches_handler() -> None:
    """products-contract.json is the exact output of products_handler on fixed input.

    The handler reads the bundled products.json (static file), so two runs
    produce identical bytes provided the file is unchanged.

    Killed mutants:
    - "extra_field": "value" injected into a product dict via _project_sheet
      → test fails (extra key present in handler output, absent on disk)
    """
    contract = _build_contract()

    if os.environ.get("UPDATE_DATA_SHARING_CONTRACT") == "1":
        _FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _FIXTURE_PATH.write_text(
            json.dumps(contract, indent=2, ensure_ascii=False) + "\n"
        )
        pytest.skip(
            "products-contract.json regenerated — "
            "re-run without UPDATE_DATA_SHARING_CONTRACT=1 to assert"
        )

    assert _FIXTURE_PATH.exists(), (
        f"products-contract.json not found at {_FIXTURE_PATH}.\n"
        "Run with UPDATE_DATA_SHARING_CONTRACT=1 to generate it."
    )
    # Text, not parsed values (review g5 cycle 1 A-W6): Python's `True == 1` would let a
    # bool-to-int drift through, and the portal's `=== true` checks would see it.
    on_disk_text = _FIXTURE_PATH.read_text()
    expected_text = json.dumps(contract, indent=2, ensure_ascii=False) + "\n"
    if on_disk_text != expected_text:
        diff = "\n".join(difflib.unified_diff(
            on_disk_text.splitlines(),
            expected_text.splitlines(),
            fromfile="on_disk", tofile="from_handler", lineterm="",
        ))
        pytest.fail(
            "products-contract.json does not match handler output.\n"
            "Run with UPDATE_DATA_SHARING_CONTRACT=1 to regenerate.\n\n" + diff
        )
