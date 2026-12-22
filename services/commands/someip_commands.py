"""SOME/IP actuator definitions and typed-value helper.

Spec: .kiro/specs/2026-12-02-fwe-edge-interfaces task T12.2a.

The seven SOME/IP actuator rows match the seed table in T12.1
(signal_catalog_seed.json rows 1331-1337; test_someip_commands pins the two together).
Refusal messages never echo the caller's value (any size), as the generic path's signalId refusal.
"""
from __future__ import annotations

import math
import re

# ── Actuator table ────────────────────────────────────────────────────────────
#
# keyed by commandName; values carry signalId, FQN, signalType, and timeoutMs.
# timeoutMs default from the seed table: 10000 ms (10 s), except the long-running
# INT32 variant which uses 30000 ms (30 s).

SOMEIP_ACTUATORS: dict = {
    'someip_set_int32': {
        'signalId': 1331,
        'fqn': 'Vehicle.actuator1',
        'signalType': 'INT32',
        'timeoutMs': 10000,
    },
    'someip_set_int64': {
        'signalId': 1332,
        'fqn': 'Vehicle.actuator2',
        'signalType': 'INT64',
        'timeoutMs': 10000,
    },
    'someip_set_boolean': {
        'signalId': 1333,
        'fqn': 'Vehicle.actuator3',
        'signalType': 'BOOLEAN',
        'timeoutMs': 10000,
    },
    'someip_set_float': {
        'signalId': 1334,
        'fqn': 'Vehicle.actuator4',
        'signalType': 'FLOAT',
        'timeoutMs': 10000,
    },
    'someip_set_double': {
        'signalId': 1335,
        'fqn': 'Vehicle.actuator5',
        'signalType': 'DOUBLE',
        'timeoutMs': 10000,
    },
    'someip_set_string': {
        'signalId': 1336,
        'fqn': 'Vehicle.actuator9',
        'signalType': 'STRING',
        'timeoutMs': 10000,
    },
    'someip_set_int32_long_running': {
        'signalId': 1337,
        'fqn': 'Vehicle.actuator20',
        'signalType': 'INT32',
        'timeoutMs': 30000,
    },
}

# ── Signal ID set for the generic-path guard ─────────────────────────────────
SOMEIP_SIGNAL_IDS: frozenset = frozenset(a['signalId'] for a in SOMEIP_ACTUATORS.values())

# ── Type limits ───────────────────────────────────────────────────────────────
_INT32_MIN = -2_147_483_648
_INT32_MAX = 2_147_483_647
_INT64_MIN = -9_223_372_036_854_775_808
_INT64_MAX = 9_223_372_036_854_775_807
_FLOAT_MAX = 3.4028234663852886e38
_INT_STR_RE = re.compile(r'-?[0-9]{1,20}')  # used with fullmatch


def typed_value(signal_type: str, raw) -> tuple:
    """Return (proto_field_name, coerced_value) for the given signal type.

    Raises ValueError with a human-readable message on any type, range, or
    format violation.  None is always refused.

    Supported signal_type values: INT32, INT64, BOOLEAN, FLOAT, DOUBLE, STRING.
    """
    if raw is None:
        raise ValueError('value is required for SOME/IP commands')

    st = signal_type.upper()

    if st in ('INT32', 'INT64'):
        # Accept int (not bool) or a decimal string matching ^-?[0-9]{1,20}$
        if isinstance(raw, bool):
            raise ValueError(
                f'value for {st} must be an integer or decimal string, not bool'
            )
        if isinstance(raw, int):
            v = raw
        elif isinstance(raw, str):
            if not _INT_STR_RE.fullmatch(raw):
                raise ValueError(f'value for {st} must be an integer or a decimal integer string')
            v = int(raw)
        else:
            raise ValueError(
                f'value for {st} must be an integer or decimal string, got {type(raw).__name__}'
            )
        if st == 'INT32':
            if not _INT32_MIN <= v <= _INT32_MAX:
                raise ValueError(f'value for INT32 must be in [{_INT32_MIN}, {_INT32_MAX}]')
            return ('int32_value', v)
        else:  # INT64
            if not _INT64_MIN <= v <= _INT64_MAX:
                raise ValueError(f'value for INT64 must be in [{_INT64_MIN}, {_INT64_MAX}]')
            return ('int64_value', v)

    if st == 'BOOLEAN':
        if isinstance(raw, bool):
            return ('boolean_value', raw)
        if isinstance(raw, str) and raw.lower() in ('true', 'false'):
            return ('boolean_value', raw.lower() == 'true')
        raise ValueError('value for BOOLEAN must be a bool or the string "true" or "false"')

    if st == 'FLOAT':
        if isinstance(raw, bool):
            raise ValueError('value for FLOAT must be a number, not bool')
        if not isinstance(raw, (int, float)):
            raise ValueError(
                f'value for FLOAT must be int or float, got {type(raw).__name__}'
            )
        try:
            v = float(raw)
        except OverflowError:  # a JSON integer literal beyond float range (309+ digits)
            raise ValueError('value for FLOAT must be finite') from None
        if not math.isfinite(v):
            raise ValueError('value for FLOAT must be finite')
        if abs(v) > _FLOAT_MAX:
            raise ValueError(f'value for FLOAT must satisfy |v| <= {_FLOAT_MAX}')
        return ('float_value', v)

    if st == 'DOUBLE':
        if isinstance(raw, bool):
            raise ValueError('value for DOUBLE must be a number, not bool')
        if not isinstance(raw, (int, float)):
            raise ValueError(
                f'value for DOUBLE must be int or float, got {type(raw).__name__}'
            )
        try:
            v = float(raw)
        except OverflowError:  # a JSON integer literal beyond float range (309+ digits)
            raise ValueError('value for DOUBLE must be finite') from None
        if not math.isfinite(v):
            raise ValueError('value for DOUBLE must be finite')
        return ('double_value', v)

    if st == 'STRING':
        if not isinstance(raw, str):
            raise ValueError(
                f'value for STRING must be a str, got {type(raw).__name__}'
            )
        if not 1 <= len(raw) <= 255:
            raise ValueError('value for STRING must be 1-255 characters')
        try:
            raw.encode('utf-8')  # a lone surrogate (JSON "\\ud800") can't go into the protobuf string field
        except UnicodeEncodeError:
            raise ValueError('value for STRING must be valid UTF-8 text') from None
        return ('string_value', raw)

    raise ValueError(f'Unknown signal_type {signal_type!r}')
