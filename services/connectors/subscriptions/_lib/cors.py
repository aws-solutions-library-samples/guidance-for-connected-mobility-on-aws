# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""CORS helpers for the subscriptions API handlers.

The single allowed origin is read from CORS_ALLOWED_ORIGIN at call time (not
import time) so that tests can monkeypatch it and Lambda cold starts always
pick up the stage-configured value.

Usage::

    from _lib.cors import cors_headers as _cors_headers
    ...
    "headers": {"Content-Type": "application/json", **_cors_headers()},
"""
from __future__ import annotations

import os
import re

ALLOWED_ORIGIN_ENV = "CORS_ALLOWED_ORIGIN"

# Accept exactly https://host or https://host:port.
# Reject: missing scheme, http://, paths (/…), trailing slash, bare "*", empty.
_ORIGIN_RE = re.compile(r"^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?$")


def cors_headers() -> dict:
    """Return ``{"Access-Control-Allow-Origin": <origin>}`` or ``{}``.

    Returns an empty dict — causing the header to be absent — when the
    configured origin is unset, empty, ``*``, an ``http://`` URL, contains a
    path, ends with ``/``, or is otherwise invalid.  Never returns ``"*"``.
    """
    origin = os.environ.get(ALLOWED_ORIGIN_ENV, "").strip()
    if _ORIGIN_RE.fullmatch(origin):
        return {"Access-Control-Allow-Origin": origin}
    return {}
