"""
sovd_payload_sizing.py — Response-size utilities for SOVD diagnostics (sidecar copy).

SIDECAR-LOCAL MODULE — copied verbatim from services/commands/sovd_payload_sizing.py.

This module is intentionally duplicated rather than cross-imported. The sim
image build does not reach into services/commands/ for source; coupling the two
services via a shared Python module would tie the sim image build to every
commands/ change and risk silent degradation if the copy path ever drifted.

The sizing threshold is anchored in spec § D4 (80 KB inline limit). Both files
are downstream of the same spec paragraph. Any future edit that changes
SIZE_THRESHOLD_BYTES MUST update BOTH this file AND
services/commands/sovd_payload_sizing.py in the same commit.

Executable invariant: services/simulation/tests/test_sovd_payload_sizing_sidecar.py
asserts that the local constant equals 81 920 and that encoded_size_bytes()
produces the same result as the commands sibling for a representative fixture.

See: services/commands/sovd_payload_sizing.py (sibling, cloud-side copy)
See: .kiro/specs/2026-09-01-cms-remote-diagnostics-sovd/decisions.md
     "Group 3 sizing helper: duplicate the constant sidecar-side, don't cross-import"
"""
from __future__ import annotations

import json

# ---------------------------------------------------------------------------
# Public constant
# ---------------------------------------------------------------------------

SIZE_THRESHOLD_BYTES: int = 80 * 1024  # 81 920 bytes


# ---------------------------------------------------------------------------
# Core sizing function
# ---------------------------------------------------------------------------

def encoded_size_bytes(payload: dict) -> int:
    """Return the byte length of *payload* when serialised as compact UTF-8 JSON.

    This is the **wire size** — the number of bytes that would appear on the
    MQTT bus or in the S3 object.  Separators ``(',', ':')`` produce the most
    compact JSON (no extra whitespace), which is also what the sidecar emits.

    Args:
        payload: Any JSON-serialisable dict.

    Returns:
        Integer byte count.
    """
    return len(json.dumps(payload, separators=(',', ':')).encode('utf-8'))


# ---------------------------------------------------------------------------
# Car-local socket encoding (spec 2026-12-10-one-cloud-connection-per-car D6)
# ---------------------------------------------------------------------------
# Sidecar-only: the commands copy decodes (command_response_handler._decode_sovd_payload)
# and never encodes, so this section has no sibling to keep in sync.

ENCODING_GZIP_B64: str = 'gzip+base64'
ENCODED_MAX_BYTES: int = 120 * 1024  # 122 880 bytes, the socket frame cap (car_local_socket.MAX_RESPONSE_BYTES)

RESPONSE_TOO_LARGE: str = 'RESPONSE_TOO_LARGE'


def _framed_size(correlation_id, payload: dict) -> int:
    """Byte length of the ``sovd_response`` frame body that would carry *payload*."""
    msg = {'type': 'sovd_response', 'correlation_id': correlation_id, 'payload': payload}
    return len(json.dumps(msg, separators=(',', ':'), ensure_ascii=False).encode('utf-8'))


def encode_for_socket(payload: dict) -> dict:
    """Return the response to send on the car-local socket for terminal *payload* (D6).

    - compact JSON ≤ ``SIZE_THRESHOLD_BYTES`` (80 KB): *payload* unchanged (inline).
    - larger: ``{correlation_id, status, command_type, encoding: "gzip+base64", data}``
      where ``data`` is base64 of gzip -9 of the compact JSON of the full payload.
    - if that envelope's frame is over ``ENCODED_MAX_BYTES`` (120 KB): a ``FAILED``
      response with ``RESPONSE_TOO_LARGE`` and a hint to scan fewer ECUs.

    Never touches S3 or any other service.
    """
    import base64
    import gzip

    if encoded_size_bytes(payload) <= SIZE_THRESHOLD_BYTES:
        return payload
    correlation_id = payload.get('correlation_id')
    raw = json.dumps(payload, separators=(',', ':')).encode('utf-8')
    envelope = {
        'correlation_id': correlation_id,
        'status': payload.get('status'),
        'command_type': payload.get('command_type'),
        'encoding': ENCODING_GZIP_B64,
        'data': base64.b64encode(gzip.compress(raw, compresslevel=9, mtime=0)).decode('ascii'),
    }
    if _framed_size(correlation_id, envelope) <= ENCODED_MAX_BYTES:
        return envelope
    return {
        'correlation_id': correlation_id,
        'status': 'FAILED',
        'command_type': payload.get('command_type'),
        'error': (
            f'{RESPONSE_TOO_LARGE}: compressed response exceeds {ENCODED_MAX_BYTES} bytes; '
            f'scan fewer ECUs per request'
        ),
        'components': {},
        'latency_ms': payload.get('latency_ms', 0),
        'storage_uri': None,
    }
