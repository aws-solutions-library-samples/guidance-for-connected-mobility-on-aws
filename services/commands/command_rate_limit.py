"""Per-caller and per-vehicle rate limiting for the CMS commands API.

Fixed-window counters in DynamoDB (PK ``pk`` S).  Limits are read from
environment variables with safe defaults at every call; no import-time AWS
client is created.

Public API
----------
consume(table, key, limit, window_s, now_s) -> (bool, int)
caller_key(caller_dict) -> str
vehicle_key(vin) -> str

Exceptions
----------
RateLimitUnavailable – raised when a DynamoDB error that is NOT a
    ConditionalCheckFailedException prevents the counter update.
"""
from __future__ import annotations

import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import mypy_boto3_dynamodb.service_resource as ddb_res


class RateLimitUnavailable(Exception):
    """Raised when the rate-limit table cannot be reached or is not configured."""


# ── limits from env ───────────────────────────────────────────────────────────

def _int_env(name: str, default: int) -> int:
    """Read an integer env var; return ``default`` on missing, non-int, or non-positive value."""
    raw = os.environ.get(name, '')
    try:
        v = int(raw)
        if v <= 0:
            return default
        return v
    except (ValueError, TypeError):
        return default


def get_window_seconds() -> int:
    return _int_env('COMMAND_RATE_LIMIT_WINDOW_SECONDS', 60)


def get_per_caller_limit() -> int:
    return _int_env('COMMAND_RATE_LIMIT_PER_CALLER', 60)


def get_per_vehicle_limit() -> int:
    return _int_env('COMMAND_RATE_LIMIT_PER_VEHICLE', 12)


def get_table_name() -> str:
    return os.environ.get('COMMAND_RATE_LIMIT_TABLE', '')


# ── key helpers ───────────────────────────────────────────────────────────────

def caller_key(caller_dict: dict) -> str:
    """Return a stable rate-limit key for a caller.

    Priority:
      1. ``sub`` claim       → ``caller#sub#<sub>``
      2. ``cognito:username`` → ``caller#user#<value>``
      3. ``email``           → ``caller#user#<value>``
      4. fallback            → ``caller#anonymous``
    """
    claims = caller_dict.get('claims') or {}
    sub = claims.get('sub') or ''
    if sub:
        return f'caller#sub#{sub}'
    username = claims.get('cognito:username') or ''
    if username:
        return f'caller#user#{username}'
    email = claims.get('email') or ''
    if email:
        return f'caller#user#{email}'
    return 'caller#anonymous'


def vehicle_key(vin: str) -> str:
    return f'vehicle#{vin}'


# ── core consume ─────────────────────────────────────────────────────────────

def consume(table, key: str, limit: int, window_s: int, now_s: float) -> tuple[bool, int]:
    """Attempt to consume one unit of the rate-limit budget for ``key``.

    Uses a DynamoDB conditional UpdateItem (ADD counter, SET TTL).  The
    condition ``attribute_not_exists(#c) OR #c < :limit`` ensures the
    counter never exceeds ``limit``.

    Returns
    -------
    (True, 0)              – request counted; budget available.
    (False, retry_after_s) – budget exhausted; ``retry_after_s >= 1``.

    Raises
    ------
    RateLimitUnavailable   – any DynamoDB error other than
                             ConditionalCheckFailedException.
    """
    import botocore.exceptions  # local import — no import-time AWS

    window_start = int(now_s) // window_s * window_s
    expires_at = window_start + 2 * window_s
    pk = f'{key}#{window_start}'

    try:
        table.update_item(
            Key={'pk': pk},
            UpdateExpression='ADD #c :one SET #e = :exp',
            ConditionExpression='attribute_not_exists(#c) OR #c < :limit',
            ExpressionAttributeNames={'#c': 'count', '#e': 'expiresAt'},
            ExpressionAttributeValues={
                ':one': 1,
                ':limit': limit,
                ':exp': expires_at,
            },
        )
        return (True, 0)
    except botocore.exceptions.ClientError as exc:
        code = exc.response.get('Error', {}).get('Code', '')
        if code == 'ConditionalCheckFailedException':
            retry_after_s = max(1, window_start + window_s - int(now_s))
            return (False, retry_after_s)
        raise RateLimitUnavailable(f'{type(exc).__name__}: {exc}') from exc
    except Exception as exc:
        raise RateLimitUnavailable(f'{type(exc).__name__}: {exc}') from exc
