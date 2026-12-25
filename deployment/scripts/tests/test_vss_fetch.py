# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""deployment/scripts/_lib/vss_fetch.py: download COVESA VSS 6.1 to the cache, refuse any SHA-256 mismatch (prompt 415).

No network: ``_download`` and the source record are replaced per test.
"""
import hashlib
import json
import sys
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _lib import vss_fetch  # noqa: E402
import fetch_vss  # noqa: E402

GOOD = b"Signal,Type,DataType\nVehicle,branch,\n"
GOOD_SHA = hashlib.sha256(GOOD).hexdigest()
URL = "https://example.invalid/vss.csv"


@pytest.fixture
def env(tmp_path, monkeypatch):
    src = tmp_path / "source.json"
    src.write_text(json.dumps({"version": "6.1", "files": {"vss-6.1.csv": {"url": URL, "sha256": GOOD_SHA}}}))
    monkeypatch.setattr(vss_fetch, "SOURCE_PATH", src)
    monkeypatch.setattr(vss_fetch, "_DEPLOYMENT", tmp_path)
    cache = tmp_path / "cache"
    monkeypatch.setenv("CMS_VSS_CACHE_DIR", str(cache))
    monkeypatch.delenv("CMS_VSS_OFFLINE", raising=False)
    calls = []

    def serve(body):
        def _dl(url):
            calls.append(url)
            return body
        monkeypatch.setattr(vss_fetch, "_download", _dl)

    serve(GOOD)
    return cache, calls, serve


def test_good_hash_is_downloaded_once_and_cached(env):
    cache, calls, _ = env
    p = vss_fetch.vss_csv_path()
    assert p == (cache / "vss-6.1.csv").resolve() and p.read_bytes() == GOOD
    assert vss_fetch.vss_csv_path() == p
    assert calls == [URL]  # second call used the verified cache


def test_wrong_hash_download_is_refused_and_not_cached(env):
    cache, _, serve = env
    serve(GOOD + b"tampered\n")
    with pytest.raises(vss_fetch.VssFetchError, match="does not match the recorded"):
        vss_fetch.vss_csv_path()
    assert not (cache / "vss-6.1.csv").exists()
    assert not cache.exists() or not any(cache.iterdir())  # no partial file left


def test_tampered_cache_is_refused(env):
    cache, calls, _ = env
    cache.mkdir()
    (cache / "vss-6.1.csv").write_bytes(GOOD + b"x")
    with pytest.raises(vss_fetch.VssFetchError, match="not the recorded"):
        vss_fetch.vss_csv_path()
    assert calls == []


def test_refresh_replaces_a_tampered_cache(env):
    cache, _, _ = env
    cache.mkdir()
    (cache / "vss-6.1.csv").write_bytes(b"old")
    assert vss_fetch.ensure("vss-6.1.csv", refresh=True).read_bytes() == GOOD


def test_offline_without_cache_fails_clearly(env, monkeypatch):
    _, calls, _ = env
    monkeypatch.setenv("CMS_VSS_OFFLINE", "1")
    with pytest.raises(vss_fetch.VssFetchError, match="it is not cached and CMS_VSS_OFFLINE=1 forbids"):
        vss_fetch.vss_csv_path()
    assert calls == []


def test_offline_with_verified_cache_works(env, monkeypatch):
    vss_fetch.vss_csv_path()
    monkeypatch.setenv("CMS_VSS_OFFLINE", "1")
    assert vss_fetch.vss_csv_path().read_bytes() == GOOD


def test_network_error_names_the_fix(env, monkeypatch):
    def _down(url):
        raise urllib.error.URLError("no route")
    monkeypatch.setattr(vss_fetch, "_download", _down)
    with pytest.raises(vss_fetch.VssFetchError, match="make -C deployment vss-fetch"):
        vss_fetch.vss_csv_path()


def test_download_refuses_non_https():
    with pytest.raises(vss_fetch.VssFetchError, match="non-HTTPS"):
        vss_fetch._download("http://github.com/x")


def test_redirect_to_http_is_refused():
    h = vss_fetch._HttpsOnlyRedirects()
    with pytest.raises(vss_fetch.VssFetchError, match="non-HTTPS"):
        h.redirect_request(None, None, 302, "Found", {}, "http://evil.invalid/vss.csv")


def test_cli_exit_codes(env, capsys):
    _, _, serve = env
    assert fetch_vss.main([]) == 0
    assert "verified" in capsys.readouterr().out
    serve(b"bad")
    assert fetch_vss.main(["--refresh"]) == 1
    assert "does not match" in capsys.readouterr().err


def test_real_source_record_is_https_and_sha256():
    src = json.loads((Path(__file__).resolve().parents[2] / "config" / "vss" / "vss-6.1.source.json").read_text())
    for name, e in src["files"].items():
        assert e["url"].startswith(("https://github.com/COVESA/vehicle_signal_specification/releases/download/v6.1/",
                                    "https://raw.githubusercontent.com/COVESA/vehicle_signal_specification/v6.1/")), name
        assert len(e["sha256"]) == 64 and int(e["sha256"], 16) >= 0, name


def test_offline_refresh_says_refresh_not_missing(env, monkeypatch):
    vss_fetch.vss_csv_path()
    monkeypatch.setenv("CMS_VSS_OFFLINE", "1")
    with pytest.raises(vss_fetch.VssFetchError, match="refresh was asked for"):
        vss_fetch.ensure("vss-6.1.csv", refresh=True)


def test_nested_name_is_cached_in_its_folder(env, tmp_path, monkeypatch):
    cache, _, _ = env
    src = json.loads(vss_fetch.SOURCE_PATH.read_text())
    src["files"]["obd-overlay/OBD/OBD.vspec"] = {"url": URL, "sha256": GOOD_SHA}
    vss_fetch.SOURCE_PATH.write_text(json.dumps(src))
    assert vss_fetch.ensure("obd-overlay/OBD/OBD.vspec") == (cache / "obd-overlay" / "OBD" / "OBD.vspec").resolve()


def test_name_outside_the_cache_is_refused(env):
    src = json.loads(vss_fetch.SOURCE_PATH.read_text())
    src["files"]["../escape.csv"] = {"url": URL, "sha256": GOOD_SHA}
    vss_fetch.SOURCE_PATH.write_text(json.dumps(src))
    with pytest.raises(vss_fetch.VssFetchError, match="outside the cache"):
        vss_fetch.ensure("../escape.csv")


class _Resp:
    def __init__(self, body):
        self.body = body

    def read(self, n):
        return self.body[:n]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_download_caps_the_size(monkeypatch):
    class _Opener:
        def open(self, url, timeout):
            return _Resp(b"x" * (vss_fetch.MAX_BYTES + 1))
    monkeypatch.setattr(vss_fetch.urllib.request, "build_opener", lambda *h: _Opener())
    with pytest.raises(vss_fetch.VssFetchError, match="larger than"):
        vss_fetch._download("https://example.invalid/big.csv")


def test_download_returns_a_body_within_the_cap(monkeypatch):
    class _Opener:
        def open(self, url, timeout):
            return _Resp(GOOD)
    monkeypatch.setattr(vss_fetch.urllib.request, "build_opener", lambda *h: _Opener())
    assert vss_fetch._download("https://example.invalid/vss.csv") == GOOD
