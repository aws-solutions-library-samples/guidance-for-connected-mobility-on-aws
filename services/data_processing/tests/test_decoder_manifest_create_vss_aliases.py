# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""POST /decoder-manifests accepts an old VSS path as an alias of its VSS 6.1 path (spec 2026-12-07-vss-6-1-signal-alignment D8).

A ``fullyQualifiedName`` not in the catalog whose renames-file new path is, is replaced by the new path before the
catalog-ID checks. Since spec 2026-12-07-retire-cms-fleet-model D6 POST writes the metadata record only (no
SIGNAL_DECODER# rows), so the alias shows in the response (``aliasedSignals``) and in which catalog ID the request is
checked against; no stored row names the old path. Old paths here come from ``deployment/config/vss/renames-6.1.json``, never literals
(``deployment/scripts/tests/test_vss_no_old_paths.py``).

Mutants (each caught here): M1 alias removed (old path refused as unknown); M2 alias applied after the ID lookup, so
the old FQN is looked up (unknown) or reported; M3 catalog-hit check skipped, so a current path that is also a renames
key is remapped (checked against the new path's ID).
"""
from __future__ import annotations

import json
import logging
import pathlib
from unittest.mock import patch

from tests.test_decoder_manifest_create_catalog_ids import _decoder, _json_body, _post, api  # noqa: E402

_RENAMES = json.loads((pathlib.Path(__file__).resolve().parents[3]
                       / 'deployment' / 'config' / 'vss' / 'renames-6.1.json').read_text(encoding='utf-8'))
_PAIRS = sorted(_RENAMES.items())
(OLD_A, NEW_A), (OLD_B, NEW_B), (OLD_C, NEW_C) = _PAIRS[0], _PAIRS[1], _PAIRS[2]
NEW_A_ID, NEW_B_ID, OLD_B_ID = 501, 502, 503


def _catalog(*rows):
    return ([{'vss_path': p, 'signal_id': sid} for p, sid in rows],)


def _signal_rows(dec):
    return [w for w in dec.writes if w['sk'].startswith('SIGNAL_DECODER#')]


def test_old_path_is_stored_under_its_new_path_with_the_new_paths_id(caplog):
    with caplog.at_level(logging.WARNING):
        status, body, dec, cat = _post(_json_body(_decoder(OLD_A)), catalog_pages=_catalog((NEW_A, NEW_A_ID)))
    assert status == 201, body
    assert _signal_rows(dec) == [] and dec.metadata_only()   # D6: metadata record only
    assert not any(OLD_A in json.dumps(w, default=str) for w in dec.writes), 'no stored row names the old path'
    assert body['aliasedSignals'] == [{'oldPath': OLD_A, 'newPath': NEW_A}]
    warns = [r for r in caplog.records if r.levelno == logging.WARNING and OLD_A in r.getMessage()]
    assert warns and "decoder manifest 'm1'" in warns[0].getMessage()


def test_no_aliases_means_no_aliased_signals_field():
    status, body, _, _ = _post(_json_body(_decoder(NEW_A)), catalog_pages=_catalog((NEW_A, NEW_A_ID)))
    assert status == 201, body
    assert not body.get('aliasedSignals')


def test_a_path_still_in_the_catalog_is_not_remapped():
    # OLD_B is a renames key but still has its own catalog row (before its rename lands): it stays OLD_B.
    status, body, dec, _ = _post(_json_body(_decoder(OLD_B)),
                                 catalog_pages=_catalog((OLD_B, OLD_B_ID), (NEW_B, NEW_B_ID)))
    assert status == 201, body
    assert dec.metadata_only()
    assert not body.get('aliasedSignals')
    # Checked against OLD_B's own ID, not NEW_B's: NEW_B's ID is a mismatch on OLD_B (M3 would remap and accept it).
    status, body, dec, _ = _post(_json_body(_decoder(OLD_B, signalId=NEW_B_ID)),
                                 catalog_pages=_catalog((OLD_B, OLD_B_ID), (NEW_B, NEW_B_ID)))
    assert status == 400, body
    assert body['mismatchedSignals'] == [
        {'fullyQualifiedName': OLD_B, 'signalId': str(NEW_B_ID), 'catalogSignalId': OLD_B_ID}]
    assert dec.writes == []


def test_old_path_plus_its_new_path_is_a_duplicate_and_nothing_is_written():
    status, body, dec, _ = _post(_json_body(_decoder(OLD_A), _decoder(NEW_A)),
                                 catalog_pages=_catalog((NEW_A, NEW_A_ID)))
    assert status == 400, body
    assert body['duplicateSignals'] == [NEW_A]
    assert dec.writes == []


def test_old_path_whose_new_path_is_not_in_the_catalog_is_unknown():
    status, body, dec, _ = _post(_json_body(_decoder(OLD_C)), catalog_pages=_catalog((NEW_A, NEW_A_ID)))
    assert status == 400, body
    assert body['unknownSignals'] == [OLD_C]
    assert NEW_C not in body['unknownSignals']
    assert dec.writes == []


def test_request_signal_id_is_checked_against_the_new_paths_id():
    status, body, dec, _ = _post(_json_body(_decoder(OLD_A, signalId=NEW_A_ID + 1)),
                                 catalog_pages=_catalog((NEW_A, NEW_A_ID)))
    assert status == 400, body
    assert body['mismatchedSignals'] == [
        {'fullyQualifiedName': NEW_A, 'signalId': str(NEW_A_ID + 1), 'catalogSignalId': NEW_A_ID}]
    assert dec.writes == []

    status, body, dec, _ = _post(_json_body(_decoder(OLD_A, signalId=NEW_A_ID)),
                                 catalog_pages=_catalog((NEW_A, NEW_A_ID)))
    assert status == 201, body
    assert dec.metadata_only() and body['aliasedSignals'] == [{'oldPath': OLD_A, 'newPath': NEW_A}]


def test_catalog_is_scanned_once_per_request():
    status, body, _, cat = _post(_json_body(_decoder(OLD_A), _decoder(NEW_B)),
                                 catalog_pages=_catalog((NEW_A, NEW_A_ID), (NEW_B, NEW_B_ID)))
    assert status == 201, body
    assert len(cat.calls) == 1


def test_renames_unavailable_when_needed_is_500_and_nothing_is_written():
    mod = api._vss_aliases_module()
    with patch.object(mod, 'load_renames', side_effect=mod.RenamesUnavailable('missing')):
        status, body, dec, _ = _post(_json_body(_decoder(OLD_A)), catalog_pages=_catalog((NEW_A, NEW_A_ID)))
        assert status == 500, body
        assert 'renames' in body['error'] and 'Nothing was written' in body['error']
        assert dec.writes == []

        # Not needed (every path is in the catalog): the request still succeeds.
        status, body, dec, _ = _post(_json_body(_decoder(NEW_A)), catalog_pages=_catalog((NEW_A, NEW_A_ID)))
        assert status == 201, body
