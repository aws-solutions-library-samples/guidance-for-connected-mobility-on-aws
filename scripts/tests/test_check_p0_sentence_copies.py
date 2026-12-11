"""Tests for scripts/check-p0-sentence-copies.sh (spec S3 / FW3).

The script compares CMS p0FirstSentences.json against AVX:
  - at the pinned commit stored in .avx-commit, AND
  - at HEAD of the AVX checkout.
It also checks that CMS _ALERT_TEMPLATE matches AVX DTC_TO_TEMPLATE EVT_ rows.

The test builds a minimal temp AVX git repo for each scenario so it does not
depend on the live AVX checkout.

Mutant coverage (required by spec):
  - Remove HEAD comparison → test_head_sentence_changed_exit_1 fails.
  - Remove template check  → test_template_id_differs_exit_1 fails.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "check-p0-sentence-copies.sh"

# Minimal fixtures — parsed by ast in the script, so they must be valid Python.
_SENTENCES_A = '{"pullover_safe_location": "pull over at the next safe location."}\n'
_SENTENCES_B = '{"pullover_safe_location": "pull over right now — do not delay."}\n'

_CATALOG_MATCH = (
    'DTC_TO_TEMPLATE: dict = {\n'
    '    "EVT_TIRE_FAST_LEAK": {"template": "pullover_safe_location"},\n'
    '}\n'
)
_CATALOG_MISMATCH = (
    'DTC_TO_TEMPLATE: dict = {\n'
    '    "EVT_TIRE_FAST_LEAK": {"template": "stay_call_911"},\n'
    '}\n'
)
_ROUTES_MATCH = (
    '_ALERT_TEMPLATE: dict[str, str] = {\n'
    '    "EVT_TIRE_FAST_LEAK": "pullover_safe_location",\n'
    '}\n'
)


def _make_avx_repo(tmp_path: Path, sentences: str, catalog: str) -> tuple[Path, str]:
    """Create a minimal AVX git repo. Returns (repo_path, HEAD_sha == pin_sha)."""
    repo = tmp_path / "avx"
    repo.mkdir()
    for cmd in (
        ["git", "init", str(repo)],
        ["git", "-C", str(repo), "config", "user.email", "t@t.com"],
        ["git", "-C", str(repo), "config", "user.name", "T"],
    ):
        subprocess.run(cmd, check=True, capture_output=True)

    sup = repo / "agents" / "supervisor"
    sup.mkdir(parents=True)
    (sup / "p0_first_sentences.json").write_text(sentences)
    (sup / "dtc_response_catalog.py").write_text(catalog)

    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"],
                   check=True, capture_output=True)
    sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"]
    ).decode().strip()
    return repo, sha


def _run(avx_repo: Path, avx_ref: str,
         cms_sentences: Path, cms_routes: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["CMS_SENTENCES_FILE"] = str(cms_sentences)
    env["CMS_ROUTES_FILE"] = str(cms_routes)
    return subprocess.run(
        [str(SCRIPT), str(avx_repo), avx_ref],
        env=env, capture_output=True, text=True,
    )


def test_equal_sentences_and_templates_exit_0(tmp_path):
    """CMS matches AVX at both pin and HEAD, templates agree → exit 0."""
    avx, sha = _make_avx_repo(tmp_path, _SENTENCES_A, _CATALOG_MATCH)
    cms_s = tmp_path / "sentences.json"
    cms_s.write_text(_SENTENCES_A)
    cms_r = tmp_path / "routes.py"
    cms_r.write_text(_ROUTES_MATCH)

    result = _run(avx, sha, cms_s, cms_r)
    assert result.returncode == 0, result.stdout + result.stderr


def test_head_sentence_changed_exit_1(tmp_path):
    """AVX HEAD changes a sentence that CMS still holds from the pin → exit 1.

    This test fails when the script's HEAD comparison is removed (mutant).
    """
    avx, pin_sha = _make_avx_repo(tmp_path, _SENTENCES_A, _CATALOG_MATCH)

    # Advance HEAD with a changed sentence.
    sup = avx / "agents" / "supervisor"
    (sup / "p0_first_sentences.json").write_text(_SENTENCES_B)
    subprocess.run(["git", "-C", str(avx), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(avx), "commit", "-m", "change"],
                   check=True, capture_output=True)

    # CMS still holds the original (pin-era) content.
    cms_s = tmp_path / "sentences.json"
    cms_s.write_text(_SENTENCES_A)
    cms_r = tmp_path / "routes.py"
    cms_r.write_text(_ROUTES_MATCH)

    result = _run(avx, pin_sha, cms_s, cms_r)
    assert result.returncode == 1, result.stdout + result.stderr


def test_template_id_differs_exit_1(tmp_path):
    """CMS _ALERT_TEMPLATE has a different template id than AVX DTC_TO_TEMPLATE → exit 1.

    This test fails when the template check is removed (mutant).
    """
    avx, sha = _make_avx_repo(tmp_path, _SENTENCES_A, _CATALOG_MISMATCH)
    cms_s = tmp_path / "sentences.json"
    cms_s.write_text(_SENTENCES_A)
    # CMS still says pullover_safe_location; AVX now says stay_call_911.
    cms_r = tmp_path / "routes.py"
    cms_r.write_text(_ROUTES_MATCH)

    result = _run(avx, sha, cms_s, cms_r)
    assert result.returncode == 1, result.stdout + result.stderr


def test_missing_avx_repo_exit_2(tmp_path):
    """AVX repo does not exist → exit 2."""
    cms_s = tmp_path / "sentences.json"
    cms_s.write_text(_SENTENCES_A)
    cms_r = tmp_path / "routes.py"
    cms_r.write_text(_ROUTES_MATCH)

    result = _run(tmp_path / "nonexistent", "HEAD", cms_s, cms_r)
    assert result.returncode == 2, result.stdout + result.stderr
