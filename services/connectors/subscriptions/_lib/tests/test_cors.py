# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for _lib/cors.py — CORS_ALLOWED_ORIGIN validation."""
import importlib
import os

import pytest

# _lib is on sys.path via conftest.py
from _lib.cors import ALLOWED_ORIGIN_ENV, cors_headers


# ---------------------------------------------------------------------------
# Valid origins
# ---------------------------------------------------------------------------

class TestValidOrigins:
    def test_https_plain_domain(self, monkeypatch):
        monkeypatch.setenv(ALLOWED_ORIGIN_ENV, "https://portal.example.com")
        assert cors_headers() == {"Access-Control-Allow-Origin": "https://portal.example.com"}

    def test_https_with_port(self, monkeypatch):
        monkeypatch.setenv(ALLOWED_ORIGIN_ENV, "https://localhost:3000")
        assert cors_headers() == {"Access-Control-Allow-Origin": "https://localhost:3000"}

    def test_https_with_max_port(self, monkeypatch):
        monkeypatch.setenv(ALLOWED_ORIGIN_ENV, "https://example.com:65535")
        assert cors_headers() == {"Access-Control-Allow-Origin": "https://example.com:65535"}

    def test_strips_whitespace(self, monkeypatch):
        monkeypatch.setenv(ALLOWED_ORIGIN_ENV, "  https://portal.example.com  ")
        assert cors_headers() == {"Access-Control-Allow-Origin": "https://portal.example.com"}

    def test_reads_env_at_call_time_not_import_time(self, monkeypatch):
        """The module must NOT cache the env var at import time."""
        monkeypatch.delenv(ALLOWED_ORIGIN_ENV, raising=False)
        assert cors_headers() == {}
        monkeypatch.setenv(ALLOWED_ORIGIN_ENV, "https://example.com")
        # Same import, same call — must reflect the new value
        assert cors_headers() == {"Access-Control-Allow-Origin": "https://example.com"}


# ---------------------------------------------------------------------------
# Invalid / rejected origins — must return {}
# ---------------------------------------------------------------------------

class TestRejectedOrigins:
    @pytest.mark.parametrize("bad", [
        "",                                 # unset / empty
        "*",                                # wildcard — never allowed
        "http://example.com",               # insecure scheme
        "http://localhost:3000",            # http with port
        "https://example.com/",             # trailing slash
        "https://example.com/path",         # contains a path
        "https://example.com?query=1",      # query string
        "ftp://example.com",                # wrong scheme
        "example.com",                      # missing scheme
        "https://",                         # empty host
    ])
    def test_rejects_invalid(self, monkeypatch, bad):
        monkeypatch.setenv(ALLOWED_ORIGIN_ENV, bad)
        result = cors_headers()
        assert result == {}, f"Expected {{}} for {bad!r}, got {result!r}"
        # Critical: never leak "*"
        assert result.get("Access-Control-Allow-Origin") != "*"

    def test_unset_returns_empty(self, monkeypatch):
        monkeypatch.delenv(ALLOWED_ORIGIN_ENV, raising=False)
        result = cors_headers()
        assert result == {}
        assert "Access-Control-Allow-Origin" not in result

    def test_never_returns_wildcard(self, monkeypatch):
        """Explicit guard: no matter what the env contains, '*' is never returned."""
        for value in ("*", "", "http://evil.com", "https://ok.com"):
            monkeypatch.setenv(ALLOWED_ORIGIN_ENV, value)
            assert cors_headers().get("Access-Control-Allow-Origin") != "*"
