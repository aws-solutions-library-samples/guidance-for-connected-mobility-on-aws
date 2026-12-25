"""The generator's OBD and custom-decoding readers take signal IDs only from the catalog.

issues/2026-12-08-generator-obd-custom-trust-row-id: they used to fall back to a decoder row's own ``signalId``
when the catalog had no row for the FQN. Two writers have set that field to a position in FQN order.

Mutants (each caught here): G5a custom fallback to the row ID; G5b OBD fallback to the row ID; G5c DTC_INFO skip
after the catalog check; G5d ambiguous catalog path keeps the last ID; G5e catalog accepts a bool ID; G5f row-ID
mismatch not checked.
"""
from __future__ import annotations

import os
import sys
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from generate_decoder_manifest import (  # noqa: E402
    UDS_ECU_FQNS,
    catalog_ids_from_rows,
    custom_rows_from_items,
    obd_rows_from_items,
)

OBD_PARAMS = {"pidResponseLength": 4, "serviceMode": 1, "pid": 12, "startByte": 0, "byteLength": 2,
              "bitRightShift": 0, "bitMaskLength": 16, "scaling": 0.25, "offset": 0.0}


def _custom(fqn, signal_id=None):
    row = {"fullyQualifiedName": fqn, "signalDecoderType": "CUSTOM_DECODING_SIGNAL", "interfaceId": "SOMEIP",
           "dataType": "DOUBLE"}
    if signal_id is not None:
        row["signalId"] = signal_id
    return row


def _obd(fqn, signal_id=None):
    row = {"fullyQualifiedName": fqn, "signalDecoderType": "OBD_SIGNAL", "interfaceId": "0",
           "signalDecoderPayloadType": "JSON", "signalDecoderPayload": dict(OBD_PARAMS)}
    if signal_id is not None:
        row["signalId"] = signal_id
    return row


READERS = {"custom": (custom_rows_from_items, _custom), "obd": (obd_rows_from_items, _obd)}


@pytest.mark.parametrize("kind", sorted(READERS))
def test_catalog_id_is_used_with_or_without_a_row_id(kind):
    read, make = READERS[kind]
    out = read([make("Vehicle.A", 1300), make("Vehicle.B")], {"Vehicle.A": 1300, "Vehicle.B": 1301})
    assert sorted((r[0], r[1]) for r in out) == [("Vehicle.A", 1300), ("Vehicle.B", 1301)]


@pytest.mark.parametrize("kind", sorted(READERS))
def test_uncatalogued_fqn_is_refused_even_with_a_row_id(kind):
    read, make = READERS[kind]
    assert read([make("Vehicle.A", 1300)], {"Vehicle.A": 1300})   # control
    with pytest.raises(RuntimeError, match=r"^Vehicle\.New: no signal_id in the signal catalog"):
        read([make("Vehicle.A", 1300), make("Vehicle.New", 1301)], {"Vehicle.A": 1300})


@pytest.mark.parametrize("kind", sorted(READERS))
@pytest.mark.parametrize("row_id", [7, True, -3, "1.9", "abc"])
def test_row_id_that_is_not_the_catalog_id_is_refused(kind, row_id):
    read, make = READERS[kind]
    with pytest.raises(RuntimeError, match=r"^Vehicle\.A: "):
        read([make("Vehicle.A", row_id)], {"Vehicle.A": 1})


def test_dtc_info_rows_are_skipped_without_a_catalog_row():
    rows = [_custom(fqn, 901 + i) for i, fqn in enumerate(UDS_ECU_FQNS)] + [_custom("Vehicle.A", 1300)]
    try:
        out = custom_rows_from_items(rows, {"Vehicle.A": 1300})
    except RuntimeError as e:
        raise AssertionError(f"a DTC_INFO row was refused for having no catalog row: {e}") from None
    assert [(r[0], r[1]) for r in out] == [("Vehicle.A", 1300)]


def test_catalog_rows_with_two_ids_for_one_path_are_refused_not_last_wins():
    ids = catalog_ids_from_rows([{"vss_path": "Vehicle.A", "signal_id": 1300},
                                 {"vss_path": "Vehicle.A", "signal_id": 1301},
                                 {"vss_path": "Vehicle.B", "signal_id": Decimal("1302")},
                                 {"vss_path": "Vehicle.B", "signal_id": "1302"}])   # an alias row: same ID
    assert ids == {"Vehicle.A": None, "Vehicle.B": 1302}
    for read, make in READERS.values():
        assert read([make("Vehicle.B")], ids)[0][1] == 1302
        with pytest.raises(RuntimeError, match=r"^Vehicle\.A: signal catalog rows give this vss_path different"):
            read([make("Vehicle.A")], ids)


@pytest.mark.parametrize("junk", [True, False, -3, "abc", Decimal("1.5"), "", None])
def test_catalog_rows_without_a_usable_id_are_left_out(junk):
    ids = catalog_ids_from_rows([{"vss_path": "Vehicle.A", "signal_id": junk},
                                 {"vss_path": "Vehicle.B", "signal_id": 5},
                                 {"signal_id": 6}, {"vss_path": "", "signal_id": 7}])
    assert ids == {"Vehicle.B": 5}
