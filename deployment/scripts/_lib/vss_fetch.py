# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Download COVESA VSS 6.1 at build time instead of shipping it (user 2026-12-17, prompt 415).

The files to fetch, their URLs and their SHA-256 digests are in ``deployment/config/vss/vss-6.1.source.json``. Each
file is downloaded once to a gitignored cache (``deployment/.cache/vss/``, or ``$CMS_VSS_CACHE_DIR``) and used from
there. A download, or a cached copy, whose SHA-256 differs from the recorded one is refused: a mismatching download is
never written to the cache, and a mismatching cached copy is never read.

Environment:

- ``CMS_VSS_CACHE_DIR``: cache directory (default ``deployment/.cache/vss``).
- ``CMS_VSS_OFFLINE=1``: never download; use the cache or fail.

CLI: ``python3 deployment/scripts/fetch_vss.py`` (``make -C deployment vss-fetch``).
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

_DEPLOYMENT = Path(__file__).resolve().parents[2]
SOURCE_PATH = _DEPLOYMENT / "config" / "vss" / "vss-6.1.source.json"
DEFAULT_CACHE_DIR = _DEPLOYMENT / ".cache" / "vss"

#: The VSS CSV export is ~340 KB; anything far larger is not the file we pinned.
MAX_BYTES = 16 * 1024 * 1024
TIMEOUT_S = 60


class VssFetchError(RuntimeError):
    """The VSS file could not be provided: offline with no cache, a download failure, or a SHA-256 mismatch."""


class _HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise VssFetchError(f"refusing a redirect to a non-HTTPS URL: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _source() -> dict:
    return json.loads(SOURCE_PATH.read_text(encoding="utf-8"))


def cache_dir() -> Path:
    return Path(os.environ.get("CMS_VSS_CACHE_DIR") or DEFAULT_CACHE_DIR)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _download(url: str) -> bytes:
    """GET ``url`` over HTTPS (redirects must stay HTTPS); at most MAX_BYTES."""
    if not url.startswith("https://"):
        raise VssFetchError(f"refusing a non-HTTPS URL: {url}")
    opener = urllib.request.build_opener(_HttpsOnlyRedirects())
    with opener.open(url, timeout=TIMEOUT_S) as resp:
        data = resp.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise VssFetchError(f"{url} is larger than {MAX_BYTES} bytes; not the pinned file")
    return data


def verify(data: bytes, expected_sha256: str, what: str) -> None:
    """Raise VssFetchError unless ``data`` hashes to ``expected_sha256``."""
    got = _sha256_bytes(data)
    if got != expected_sha256:
        raise VssFetchError(
            f"{what}: SHA-256 {got} does not match the recorded {expected_sha256} "
            f"({SOURCE_PATH.relative_to(_DEPLOYMENT.parent)}); refusing it"
        )


def ensure(name: str = "vss-6.1.csv", *, refresh: bool = False) -> Path:
    """Path to the verified cached copy of ``name``, downloading it first if needed."""
    src = _source()
    entry = src["files"].get(name)
    if entry is None:
        raise VssFetchError(f"{name} is not listed in {SOURCE_PATH.name}")
    expected = entry["sha256"].lower()
    root = cache_dir().resolve()
    path = (root / name).resolve()
    if root not in path.parents:
        raise VssFetchError(f"{name} resolves outside the cache directory {root}")

    if path.exists() and not refresh:
        got = _sha256_file(path)
        if got == expected:
            return path
        raise VssFetchError(
            f"cached {path} has SHA-256 {got}, not the recorded {expected}. Delete it and run "
            f"`make -C deployment vss-fetch` (or fetch_vss.py --refresh)."
        )

    if os.environ.get("CMS_VSS_OFFLINE") == "1":
        state = "refresh was asked for" if path.exists() else "it is not cached"
        raise VssFetchError(
            f"{path}: {state} and CMS_VSS_OFFLINE=1 forbids downloading. Run `make -C deployment vss-fetch` while online "
            f"(source {entry['url']}), or point CMS_VSS_CACHE_DIR at a directory that holds {name}."
        )
    try:
        data = _download(entry["url"])
    except (urllib.error.URLError, OSError) as exc:
        raise VssFetchError(
            f"could not download COVESA VSS {src['version']} ({entry['url']}): {exc}. COVESA VSS is not shipped in "
            f"this repo; the build downloads it. Go online and run `make -C deployment vss-fetch`, or point "
            f"CMS_VSS_CACHE_DIR at a directory that holds a verified {name}."
        ) from exc
    verify(data, expected, entry["url"])

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return path


def vss_csv_path() -> Path:
    """The verified VSS 6.1 CSV export (``vss.csv`` from the v6.1 release)."""
    return ensure("vss-6.1.csv")


def ensure_all(*, refresh: bool = False) -> list[Path]:
    return [ensure(n, refresh=refresh) for n in sorted(_source()["files"])]
