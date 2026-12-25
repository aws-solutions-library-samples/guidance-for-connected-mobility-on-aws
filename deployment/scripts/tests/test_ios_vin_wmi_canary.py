# SPDX-License-Identifier: Apache-2.0
"""VIN WMI canary guard for the iOS client.

``clients/ios/`` ships verbatim to the public mirror. Any 17-character VIN
string in iOS sources or test fixtures that starts with a well-known real-world
WMI (Honda ``1HG``, Toyota ``2T1``, Ford Mustang Mach-E ``1FM``, ...) is a
canary — it names a real manufacturer where the CMS public story uses the
fictional ``Meridian`` brand.

G3 and G5 of the 2026-12-09 CMS release readiness audit found 11 occurrences
of the Honda WMI ``1HGBH41JXMN...`` across the iOS target. This test is the
drift guard: a future contributor re-introducing a Honda-WMI VIN string fails
the suite.

Scope: Honda WMI only. Other WMIs the audit lists under "Follow-ons"
(``2T1BUHE2XEC020374`` Toyota, ``1FMCU0F70MUA12345`` Ford, etc.) are not
part of this gate and are tracked on the backlog row
``Retire 1FA-WMI references in tests``; they can be added to this guard in a
follow-on without changing its shape.

Mutation-proof set:

* re-introducing any ``1HGBH41JXMN<any 6 chars>`` string under ``clients/ios/``
  makes this test FAIL;
* emptying the ``_HONDA_WMI_PATTERNS`` set makes this test not catch anything
  (so the test itself becomes degenerate); a follow-on could add a
  ``test_canary_pattern_must_be_nonempty`` to pin that too.

Run:

    cd ~/connected-mobility-guidance-on-aws
    .venv/bin/python -m pytest deployment/scripts/tests/test_ios_vin_wmi_canary.py -q
"""
from __future__ import annotations

import re
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_IOS = _REPO / "clients" / "ios"

# Honda WMI used historically in CMS iOS fixtures. The pattern is
# 17 characters: the WMI ``1HGBH41JXMN`` (positions 1-11) followed by 6
# digits/chars (positions 12-17). Match the WMI portion anywhere in a line.
_HONDA_WMI_PATTERNS: tuple[str, ...] = (
    r"1HGBH41JXMN[A-Z0-9]{6}",
)

# Files whose content is not source: binaries, media, etc. Mustn't walk into
# those. The .git tree is skipped by Path iteration below (no .git inside
# clients/ios since worktrees hold .git/info/exclude at the worktree root).
_BINARY_SUFFIXES = {".jpg", ".png", ".webp", ".heic", ".mov", ".mp4",
                    ".pdf", ".ipa", ".zip", ".pem", ".p12", ".ttf", ".otf"}


def _iter_text_files(root: Path):
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if path.suffix.lower() in _BINARY_SUFFIXES:
            continue
        # xcuserdata and build artefacts
        parts = set(path.parts)
        if any(p in parts for p in ("xcuserdata", "DerivedData", ".build", "node_modules")):
            continue
        try:
            yield path, path.read_text(errors="replace")
        except (OSError, UnicodeDecodeError):
            continue


def test_no_honda_wmi_in_ios_sources():
    """No file under ``clients/ios/`` carries a Honda-WMI VIN string."""
    patterns = [re.compile(p) for p in _HONDA_WMI_PATTERNS]
    hits: list[tuple[str, int, str]] = []
    for path, text in _iter_text_files(_IOS):
        for i, line in enumerate(text.splitlines(), 1):
            for pat in patterns:
                if pat.search(line):
                    hits.append((str(path.relative_to(_REPO)), i, line.strip()))
                    break
    assert not hits, (
        "Honda-WMI VIN strings found under clients/ios/. Each is a public-mirror canary.\n"
        + "\n".join(f"  {p}:{i}  {ln[:120]}" for p, i, ln in hits)
    )


def test_canary_pattern_is_nonempty():
    """Guard the guard: emptying ``_HONDA_WMI_PATTERNS`` disables the check."""
    assert _HONDA_WMI_PATTERNS, "_HONDA_WMI_PATTERNS is empty; the canary guard would never catch anything."
    for p in _HONDA_WMI_PATTERNS:
        assert re.compile(p), f"Pattern {p!r} is not a valid regex."
