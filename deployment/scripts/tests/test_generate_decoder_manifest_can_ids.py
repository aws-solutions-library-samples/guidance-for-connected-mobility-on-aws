"""generate_decoder_manifest.can_rows_from_items: where a CAN signal's ID comes from.

Only the catalog supplies the ID. A row whose FQN has no catalog ID is refused, never given its
position in FQN order or a writer's positional ``signalId``; a row ``signalId`` that disagrees with
the catalog is refused (issues/2026-12-07-signal-catalog-positional-id-collision).
"""
from __future__ import annotations

import base64
import json
import os
import sys
from decimal import Decimal

import pytest
import zstandard

_SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from generate_decoder_manifest import can_rows_from_items  # noqa: E402

_PARAMS = {"messageId": 291, "startBit": 0, "length": 16, "factor": 1.0, "offset": 0.0}


def _payload() -> str:
    return base64.b64encode(zstandard.ZstdCompressor().compress(json.dumps(_PARAMS).encode())).decode()


def _row(fqn: str, signal_id=None, decoder_type=None) -> dict:
    r = {"fullyQualifiedName": fqn, "signalDecoderPayload": _payload(), "interfaceId": "1"}
    if signal_id is not None:
        r["signalId"] = signal_id
    if decoder_type is not None:
        r["signalDecoderType"] = decoder_type
    return r


def _ids(out: list) -> dict:
    return {fqn: sid for fqn, sid, _iface, _params in out}


def test_catalog_id_is_used():
    out = can_rows_from_items([_row("Vehicle.Speed")], {"Vehicle.Speed": 66})
    assert _ids(out) == {"Vehicle.Speed": 66}
    assert out[0][3] == _PARAMS


@pytest.mark.parametrize("row_id", [66, Decimal("66"), "66"])
def test_row_id_agreeing_with_catalog_is_accepted(row_id):
    out = can_rows_from_items([_row("Vehicle.Speed", signal_id=row_id)], {"Vehicle.Speed": 66})
    assert _ids(out) == {"Vehicle.Speed": 66}


def test_row_with_no_id_anywhere_is_refused_not_given_its_position():
    # Sorted by FQN, "Vehicle.A.Unknown" is position 1, and 1 is Vehicle.B.Real's catalog ID:
    # the old fallback sent two different signals to the car under ID 1.
    rows = [_row("Vehicle.B.Real"), _row("Vehicle.A.Unknown")]
    with pytest.raises(RuntimeError, match=r"^Vehicle\.A\.Unknown: no signal_id in the signal catalog"):
        can_rows_from_items(rows, {"Vehicle.B.Real": 1})


def test_uncatalogued_fqn_is_refused_even_with_a_row_id():
    # data_processing_api.create_decoder_manifest and seed_decoder_and_campaign write a position here.
    rows = [_row("Vehicle.B.Real", signal_id=1), _row("Vehicle.A.NewDbcSignal", signal_id=1)]
    with pytest.raises(RuntimeError, match=r"^Vehicle\.A\.NewDbcSignal: no signal_id in the signal catalog"):
        can_rows_from_items(rows, {"Vehicle.B.Real": 1})


@pytest.mark.parametrize("row_id", [7, 0, Decimal("0"), "7"])
def test_row_id_disagreeing_with_catalog_is_refused(row_id):
    with pytest.raises(RuntimeError, match=r"^Vehicle\.Speed: decoder row signalId .* != catalog signal_id 5$"):
        can_rows_from_items([_row("Vehicle.Speed", signal_id=row_id)], {"Vehicle.Speed": 5})


@pytest.mark.parametrize("row_id", [Decimal("5.5"), -5, "abc", "NaN", "Infinity"])
def test_invalid_row_id_is_refused_naming_the_fqn(row_id):
    with pytest.raises(RuntimeError, match=r"^Vehicle\.Speed: decoder row signalId "):
        can_rows_from_items([_row("Vehicle.Speed", signal_id=row_id)], {"Vehicle.Speed": 5})


def test_non_can_rows_are_ignored():
    rows = [_row("Vehicle.Custom.X", decoder_type="CUSTOM_DECODING_SIGNAL"), _row("Vehicle.Speed")]
    out = can_rows_from_items(rows, {"Vehicle.Speed": 66})
    assert _ids(out) == {"Vehicle.Speed": 66}
