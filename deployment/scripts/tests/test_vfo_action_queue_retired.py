"""Guard: nothing in the repo names the retired VFO action-queue table again.

CMS issue 2026-10-23-vfo-action-queue-last-references (AVX spec
2026-10-02-fi-action-queue-stage-a, T5.5). The table was exported and deleted on
2026-10-04/05; its writer, grant and storage construct went in
issues/2026-10-05-flink-vfo-action-queue-writer-removed/. This test keeps code,
config and docs from naming it again.

Not scanned: `issues/`, `.kiro/` and `CHANGELOG.md` (history), plus generated and
dependency directories. A citation of one of the issue folders in CITED_FOLDERS, such as
`2026-10-05-flink-vfo-action-queue-writer-removed`, is a history pointer and is ignored; any
other dated token that names the table is not. The folder names are literal because the public
mirror ships this test without `issues/`.

The files in ABSENCE_TESTS are the only others allowed to name the table, because each
asserts that it stays gone. An allowance covers the whole file, so a real reference added
to one of those test files would not be flagged here.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]

NAME = re.compile(
    r"vfo-action-queue|vfo_action_queue|VfoActionQueue|VFOActionQueue|vfoActionQueue|VFO_ACTION_QUEUE"
)
# A dated slug. Stripped before matching only when it is one of CITED_FOLDERS.
SLUG = re.compile(r"\d{4}-\d{2}-\d{2}-[a-z0-9-]+")
# Issue folders whose names contain the table name and that code or docs cite.
CITED_FOLDERS = frozenset({
    "2026-08-10-cms-vfo-action-queue-hardcoded-prod-table",
    "2026-10-05-flink-vfo-action-queue-writer-removed",
    "2026-10-23-vfo-action-queue-last-references",
})

SKIP_DIRS = {
    ".git", "issues", ".kiro", "node_modules", ".venv", "venv", "cdk.out", "target",
    "build", "dist", "__pycache__", ".pytest_cache", ".mypy_cache", "DerivedData",
    ".idea", ".vscode",
}
SKIP_FILES = {"CHANGELOG.md"}
MAX_BYTES = 2_000_000

THIS = "deployment/scripts/tests/test_vfo_action_queue_retired.py"
ABSENCE_TESTS = {
    THIS: "this guard",
    "deployment/stacks/test_storage_stack.py":
        "TestVfoActionQueueRetired: the storage stack defines no such table or export",
    "deployment/stacks/tests/test_flink_stack_alarm_topic_and_grants.py":
        "the Flink stack template names the table nowhere",
    "deployment/stacks/tests/test_ui_stack_no_vfo_action_queue.py":
        "main_api's env and the ui template carry no action-queue table",
    "modules/cms_ui/source/handlers/main_api/test_no_hardcoded_stage_tables.py":
        "main_api code names neither the table nor its old env var",
    "modules/flink/src/test/java/com/cms/telemetry/ActionQueueRetiredTest.java":
        "no Flink main source names the table",
    "modules/flink/src/test/java/com/cms/telemetry/FakeDtcDynamoDb.java":
        "the fake records writes to the table so the processor tests can assert there are none",
}


def _offending_lines(text: str, slugs: frozenset[str] = CITED_FOLDERS) -> list[tuple[int, str]]:
    hits = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = SLUG.sub(lambda m: "" if m.group(0) in slugs else m.group(0), line)
        if NAME.search(stripped):
            hits.append((lineno, line.strip()[:160]))
    return hits


def _scan(root: Path) -> tuple[dict[str, list[tuple[int, str]]], int]:
    found: dict[str, list[tuple[int, str]]] = {}
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith("cdk.out")]
        for name in filenames:
            if name in SKIP_FILES and Path(dirpath) == root:
                continue
            path = Path(dirpath) / name
            if path.is_symlink():
                continue
            try:
                if path.stat().st_size > MAX_BYTES:
                    continue
                data = path.read_bytes()
            except OSError:
                continue
            if b"\0" in data:
                continue
            scanned += 1
            hits = _offending_lines(data.decode("utf-8", errors="ignore"))
            if hits:
                found[path.relative_to(root).as_posix()] = hits
    return found, scanned


def test_no_file_names_the_retired_table():
    found, scanned = _scan(REPO)
    assert scanned > 1000, f"scanned only {scanned} files; the walk is not covering the repo"
    offenders = {p: h for p, h in found.items() if p not in ABSENCE_TESTS}
    assert not offenders, (
        "These files name the retired VFO action-queue table. Remove the reference (the "
        "table was deleted 2026-10-05), or, if the file asserts the table stays gone, add "
        "it to ABSENCE_TESTS with the reason:\n"
        + "\n".join(f"  {p}:{n}: {l}" for p, hits in sorted(offenders.items()) for n, l in hits)
    )


def test_every_allowed_file_still_names_the_table():
    """A stale allowance would let the next reference in that file through unseen."""
    found, _ = _scan(REPO)
    stale = sorted(p for p in ABSENCE_TESTS if p not in found)
    assert not stale, f"ABSENCE_TESTS lists files that no longer name the table: {stale}"


def test_cited_folders_exist():
    """Runs where `issues/` exists (not on the public mirror, which excludes it)."""
    issues = REPO / "issues"
    if not issues.is_dir():
        pytest.skip("issues/ not present (public mirror)")
    missing = sorted(f for f in CITED_FOLDERS if not (issues / f).is_dir())
    assert not missing, f"CITED_FOLDERS names folders that do not exist: {missing}"


def test_scan_flags_a_reference_and_ignores_a_folder_citation(tmp_path):
    (tmp_path / "issues").mkdir()
    (tmp_path / "issues" / "d.md").write_text("cms-staging-vfo-action-queue\n")
    (tmp_path / "a.py").write_text("TABLE = f'cms-{stage}-vfo-action-queue'\n")
    (tmp_path / "b.md").write_text("See issues/2026-10-05-flink-vfo-action-queue-writer-removed/.\n")
    (tmp_path / "c.py").write_text("os.environ['VFO_ACTION_QUEUE_TABLE_NAME']\n")
    (tmp_path / "e.py").write_text("BACKUP = '2026-10-05-cms-staging-vfo-action-queue'\n")
    (tmp_path / "f.md").write_text("issue 2026-10-05-flink-vfo-action-queue-writer-removed, then vfo_action_queue\n")
    found, _ = _scan(tmp_path)
    assert sorted(found) == ["a.py", "c.py", "e.py", "f.md"], found
