"""The release tag's message is scanned before it becomes the public commit message.

publish-to-github.sh squashes the release into one commit whose message is the
annotated tag's message. That text is not a file in the staged tree, so the tree
scan never reads it. These tests run the vendored publish-to-github.sh (the copy
next to this file's directory) in a scratch git repository and check that:

- a tag message that trips any rule (forbidden string, pattern, digest, even a
  warning-severity pattern) is refused before anything is staged or pushed, in
  --dry-run and in a real run;
- the refusal names the rule and never prints the matched text;
- `scan_exclude` in the config does not exempt the message;
- a clean message passes --dry-run, and a real run commits exactly that text,
  even if the tag is re-cut after the scan, with the same whitespace cleanup
  `git commit -m` applied before, and `Release <tag>` for an empty message;
- the message temp dir is removed on every path;
- a scanner error (bad config, missing PyYAML) exits 2 and is not reported as a hit.

Pushes go to a local bare repository whose path ends in
github.com/aws-solutions-library-samples/<name>.git, which satisfies the
script's org guard without any network access. Every canary below is built at
runtime and is synthetic; none is a real identifier.

Layout: in a consumer repo this file is scripts/lib/test_publish_tag_message_scan.py
and the script under test is scripts/publish-to-github.sh; in the toolkit it is
lib/test_publish_tag_message_scan.py and the script is publish-to-github.sh. Both
are `<this dir>/../publish-to-github.sh`.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import textwrap
import uuid
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
PUBLISH_SCRIPT = HERE.parent / "publish-to-github.sh"
SCANNER = HERE / "secret-scan.py"
# Consumer repo root is scripts/lib/../.. ; in the toolkit this path holds no config.
CONSUMER_CONFIG = HERE.parent.parent / ".publish-secrets-scan.yml"

TAG = "v0.0.1-tagmsg-test"

# Synthetic canaries, assembled so this file's own text never matches them.
CANARY_STRING = "zq" + "TAGCANARY" + "7731"
PATTERN_SAMPLE = "ZQTKT-" + "40917"
WARNING_SAMPLE = "zq-dev" + "@corp.example"
DIGEST_TOKEN = "ZQdigestToken" + "Abcdefgh12345"
DIGEST = "sha256:" + hashlib.sha256(DIGEST_TOKEN.encode()).hexdigest()

CLEAN_MESSAGE = "v0.0.1: first public release\n\nSee CHANGELOG.md for what changed.\n"


def _config(scan_exclude=None):
    return {
        "forbidden_strings": ["unrelated-entry-zz", CANARY_STRING],
        "forbidden_patterns": {
            "synthetic_ticket": {"regex": r"ZQTKT-[0-9]{5}", "severity": "critical"},
            "synthetic_email_warning": {
                "regex": r"zq-[a-z]+@corp\.example",
                "severity": "warning",
            },
        },
        "forbidden_digests": [DIGEST],
        "scan_exclude": scan_exclude or [],
    }


def _git(cwd, *args, env=None):
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True, capture_output=True, text=True, env=env,
    )


@pytest.fixture
def scratch(tmp_path):
    """Build a scratch repo wired to a local bare 'mirror'. Returns a helper dict."""
    if not PUBLISH_SCRIPT.is_file():
        pytest.skip(f"publish script not found next to this test: {PUBLISH_SCRIPT}")

    # Drop inherited GIT_* variables (GIT_DIR, GIT_WORK_TREE, GIT_INDEX_FILE, ...):
    # run from inside a git hook they would point every git call here at another repo.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig-global"),
        "GIT_SSH_COMMAND": "false",
        "GIT_TERMINAL_PROMPT": "0",
        "TMPDIR": str(tmp_path / "tmp"),
    })
    env.pop("GITHUB_PUSH_URL_OVERRIDE", None)
    (tmp_path / "tmp").mkdir()
    (tmp_path / "gitconfig-global").write_text("")

    mirror = tmp_path / "mirror" / "github.com" / "aws-solutions-library-samples" / "tagmsg-test.git"
    mirror.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "--bare", str(mirror)], check=True, env=env)
    mirror_url = "file://" + str(mirror)

    # A unique mktemp prefix lets the cleanup tests find this run's temp dirs.
    # macOS `mktemp -t` ignores TMPDIR, so ask mktemp where it writes.
    prefix = f"tagmsg-{uuid.uuid4().hex[:10]}-"
    probe = subprocess.run(["mktemp", "-d", "-t", prefix + "probe-XXXXXX"], check=True,
                           capture_output=True, text=True, env=env).stdout.strip()
    os.rmdir(probe)
    mktemp_dir = Path(probe).parent

    repo = tmp_path / "repo"
    (repo / "scripts" / "lib").mkdir(parents=True)
    shutil.copy2(PUBLISH_SCRIPT, repo / "scripts" / "publish-to-github.sh")
    shutil.copy2(SCANNER, repo / "scripts" / "lib" / "secret-scan.py")
    # Required since 0.6.0; this repo has no submodules, so it only prints a summary.
    shutil.copy2(HERE / "flatten-submodules.py", repo / "scripts" / "lib" / "flatten-submodules.py")
    # The drift check is not under test here; a stub that passes keeps it out of the way.
    verify = repo / "scripts" / "lib" / "verify-publish-toolkit-sync.sh"
    verify.write_text("#!/usr/bin/env bash\nexit 0\n")
    verify.chmod(0o755)

    config_path = tmp_path / "scan.yml"
    exclude_path = tmp_path / "publish-exclude"
    # Strip scripts/ from the staged tree, so the tree scan only sees README.md.
    exclude_path.write_text("scripts/\n")
    (repo / "scripts" / "lib" / "publish-config.sh").write_text(textwrap.dedent(f"""\
        export GITHUB_REMOTE_URL="{mirror_url}"
        export PUBLISH_BRANCH="main"
        export PUBLISH_EXCLUDE_FILE="{exclude_path}"
        export SECRETS_SCAN_CONFIG="{config_path}"
        export MKTEMP_PREFIX="{prefix}"
        """))
    (repo / "README.md").write_text("Neutral sample content.\n")

    _git(tmp_path, "init", "-q", "-b", "main", str(repo), env=env)
    _git(repo, "config", "user.name", "Test Publisher", env=env)
    _git(repo, "config", "user.email", "publisher@example.com", env=env)
    _git(repo, "add", "-A", env=env)
    _git(repo, "commit", "-q", "-m", "scratch", env=env)
    _git(repo, "remote", "add", "github", mirror_url, env=env)

    def write_config(cfg):
        config_path.write_text(yaml.safe_dump(cfg, sort_keys=False))

    def tag(message):
        msg_file = tmp_path / "tag-msg.txt"
        msg_file.write_text(message)
        # verbatim: keep the message exactly as given, so the script's own cleanup is what's tested.
        _git(repo, "tag", "-a", "-f", "--cleanup=verbatim", TAG, "-F", str(msg_file), env=env)

    def publish(*extra):
        args = ["bash", str(repo / "scripts" / "publish-to-github.sh"), "--tag", TAG, *extra]
        return subprocess.run(args, cwd=repo, capture_output=True, text=True, env=env)

    def mirror_refs():
        out = subprocess.run(
            ["git", "-C", str(mirror), "for-each-ref", "--format=%(refname)"],
            check=True, capture_output=True, text=True, env=env,
        ).stdout
        return [line for line in out.splitlines() if line]

    def mirror_message():
        return subprocess.run(
            ["git", "-C", str(mirror), "log", "-1", "--format=%B", "main"],
            check=True, capture_output=True, text=True, env=env,
        ).stdout

    def recut_tag_after_scan(message):
        """Put a `python3` shim first on PATH that re-cuts the tag right after the message scan."""
        real_python = shutil.which("python3", path=os.environ.get("PATH"))
        bindir = tmp_path / "shim-bin"
        bindir.mkdir()
        shim = bindir / "python3"
        shim.write_text(textwrap.dedent("""\
            #!/usr/bin/env bash
            hit=""
            for a in "$@"; do [[ "$a" == "--message-file" ]] && hit=1; done
            "$SHIM_REAL_PYTHON" "$@"; rc=$?
            if [[ -n "$hit" ]]; then
              git -C "$SHIM_REPO" tag -a -f "$SHIM_TAG" -m "$SHIM_RECUT_MESSAGE" >/dev/null 2>&1
            fi
            exit $rc
            """))
        shim.chmod(0o755)
        env.update({
            "PATH": f"{bindir}{os.pathsep}{env['PATH']}",
            "SHIM_REAL_PYTHON": real_python, "SHIM_REPO": str(repo),
            "SHIM_TAG": TAG, "SHIM_RECUT_MESSAGE": message,
        })

    def hook_rewrites_message(text):
        """Install a global prepare-commit-msg hook that appends text to every commit message."""
        hooks = tmp_path / "global-hooks"
        hooks.mkdir()
        hook = hooks / "prepare-commit-msg"
        hook.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "{text}" >> "$1"\n')
        hook.chmod(0o755)
        (tmp_path / "gitconfig-global").write_text(f"[core]\n\thooksPath = {hooks}\n")

    def hook_adds_file(name, text):
        """Install a global pre-commit hook that stages an extra file after the tree scan."""
        hooks = tmp_path / "global-hooks-tree"
        hooks.mkdir()
        hook = hooks / "pre-commit"
        hook.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "{text}" > {name}\ngit add -f {name}\n')
        hook.chmod(0o755)
        (tmp_path / "gitconfig-global").write_text(f"[core]\n\thooksPath = {hooks}\n")

    def tag_message():
        return _git(repo, "tag", "-l", "--format=%(contents)", TAG, env=env).stdout

    write_config(_config())
    yield {
        "write_config": write_config, "tag": tag, "publish": publish,
        "mirror_refs": mirror_refs, "mirror_message": mirror_message,
        "recut_tag_after_scan": recut_tag_after_scan, "tag_message": tag_message,
        "hook_rewrites_message": hook_rewrites_message, "hook_adds_file": hook_adds_file,
        "config_path": config_path, "env": env,
        "msg_dirs": lambda: sorted(p.name for p in mktemp_dir.glob(prefix + "msg-*")),
        "staging_dirs": lambda: sorted(p for p in mktemp_dir.glob(prefix + "*") if "-msg-" not in p.name),
    }
    # Dry-runs preserve their staging dir by design; remove this run's leftovers.
    for leftover in mktemp_dir.glob(prefix + "*"):
        shutil.rmtree(leftover, ignore_errors=True)


HITS = [
    # (id, message text, expected rule label, text that must never be printed)
    ("forbidden_string", f"v0.0.1\n\nBuilt for {CANARY_STRING} pilot.\n", "forbidden_strings[1]", CANARY_STRING),
    ("pattern", f"v0.0.1\n\nFixes {PATTERN_SAMPLE}.\n", "synthetic_ticket", PATTERN_SAMPLE),
    ("digest", f"v0.0.1\n\ntoken {DIGEST_TOKEN}\n", "forbidden_digest:sha256:", DIGEST_TOKEN),
    ("warning_severity", f"v0.0.1\n\nContact {WARNING_SAMPLE}\n", "synthetic_email_warning", WARNING_SAMPLE),
]


def _assert_refused_by_message_scan(result, rule, secret):
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "fails the secret scan" in output, output
    assert rule in output, output
    # Refused before the tree is even staged, so nothing else ran.
    assert "Cloning to staging dir" not in output, output
    assert secret not in output, "the matched text was printed"


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "real"])
@pytest.mark.parametrize("hit_id,message,rule,secret", HITS, ids=[h[0] for h in HITS])
def test_tag_message_with_a_hit_is_refused(scratch, dry_run, hit_id, message, rule, secret):
    scratch["tag"](message)
    extra = ["--dry-run"] if dry_run else ["--yes"]
    result = scratch["publish"](*extra)
    _assert_refused_by_message_scan(result, rule, secret)
    assert scratch["mirror_refs"]() == [], "something reached the mirror"


def test_hit_reports_the_line_number(scratch):
    scratch["tag"](f"v0.0.1\n\nline three {CANARY_STRING}\n")
    result = scratch["publish"]("--dry-run")
    assert result.returncode == 1
    assert re.search(r'"line":\s*3\b', result.stdout), result.stdout


def test_scan_exclude_does_not_exempt_the_message(scratch):
    scratch["write_config"](_config(scan_exclude=["**", "*", "**/*.txt", "<tag-message>"]))
    scratch["tag"](f"v0.0.1\n\n{CANARY_STRING}\n")
    result = scratch["publish"]("--dry-run")
    _assert_refused_by_message_scan(result, "forbidden_strings[1]", CANARY_STRING)


def test_allow_finding_does_not_exempt_the_message(scratch):
    scratch["tag"](f"v0.0.1\n\n{PATTERN_SAMPLE}\n")
    result = scratch["publish"]("--dry-run", "--allow-finding", "synthetic_ticket:<tag-message>:3")
    _assert_refused_by_message_scan(result, "synthetic_ticket", PATTERN_SAMPLE)


def test_clean_message_passes_dry_run(scratch):
    scratch["tag"](CLEAN_MESSAGE)
    result = scratch["publish"]("--dry-run")
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert re.search(r"Tag message:\s+clean", output), output
    assert scratch["mirror_refs"]() == []


def test_clean_message_is_the_published_commit_message(scratch):
    scratch["tag"](CLEAN_MESSAGE)
    result = scratch["publish"]("--yes")
    assert result.returncode == 0, result.stdout + result.stderr
    assert scratch["mirror_message"]().strip() == CLEAN_MESSAGE.strip()
    assert "refs/heads/main" in scratch["mirror_refs"]()


def test_tag_recut_after_the_scan_does_not_change_what_ships(scratch):
    """The commit uses the scanned text, never a second read of the tag."""
    scratch["tag"](CLEAN_MESSAGE)
    scratch["recut_tag_after_scan"](f"re-cut after scan {CANARY_STRING}")
    result = scratch["publish"]("--yes")
    assert result.returncode == 0, result.stdout + result.stderr
    assert CANARY_STRING in scratch["tag_message"](), "the shim did not re-cut the tag"
    published = scratch["mirror_message"]()
    assert CANARY_STRING not in published
    assert published.strip() == CLEAN_MESSAGE.strip()


def test_hook_that_rewrites_the_message_aborts_before_push(scratch):
    """A commit hook can't add unscanned text to the public message."""
    scratch["tag"](CLEAN_MESSAGE)
    scratch["hook_rewrites_message"](f"Internal-Ref: {CANARY_STRING}")
    result = scratch["publish"]("--yes")
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "differs from the scanned tag message" in output, output
    assert scratch["mirror_refs"]() == [], "a rewritten message reached the mirror"


def test_hook_that_changes_the_tree_aborts_before_push(scratch):
    """A pre-commit hook can't add an unscanned file to the published tree."""
    scratch["tag"](CLEAN_MESSAGE)
    scratch["hook_adds_file"]("INTERNAL.txt", CANARY_STRING)
    result = scratch["publish"]("--yes")
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "differs from the scanned tree" in output, output
    assert scratch["mirror_refs"]() == [], "an unscanned tree reached the mirror"


def test_published_message_keeps_the_old_whitespace_cleanup(scratch):
    """Same cleanup `commit -m` applied before: trailing spaces and extra blank lines go."""
    scratch["tag"]("\nv0.0.1 notes   \n\n\n\n- item one\t\n\n")
    result = scratch["publish"]("--yes")
    assert result.returncode == 0, result.stdout + result.stderr
    # `git log --format=%B` adds one newline after the message.
    assert scratch["mirror_message"]() == "v0.0.1 notes\n\n- item one\n\n"


def test_empty_tag_message_publishes_release_tag(scratch):
    scratch["tag"]("")
    result = scratch["publish"]("--yes")
    assert result.returncode == 0, result.stdout + result.stderr
    assert scratch["mirror_message"]().strip() == f"Release {TAG}"


@pytest.mark.parametrize("case", ["refused", "clean-dry-run", "clean-real"])
def test_message_scratch_dir_is_removed(scratch, case):
    if case == "refused":
        scratch["tag"](f"v0.0.1\n\n{CANARY_STRING}\n")
        scratch["publish"]("--dry-run")
    else:
        scratch["tag"](CLEAN_MESSAGE)
        result = scratch["publish"]("--dry-run" if case == "clean-dry-run" else "--yes")
        assert result.returncode == 0, result.stdout + result.stderr
    assert scratch["msg_dirs"]() == []
    if case == "clean-dry-run":
        # The dry-run keeps its staging dir for review; this also proves the glob looks in the right place.
        kept = scratch["staging_dirs"]()
        assert kept, "expected the preserved dry-run staging dir"
        for d in kept:
            shutil.rmtree(d)


@pytest.mark.parametrize("cause", ["bad-config", "no-pyyaml"])
def test_scanner_error_is_not_reported_as_a_hit(scratch, tmp_path, cause):
    if cause == "bad-config":
        scratch["config_path"].write_text("forbidden_strings: []\n")  # missing required keys -> exit 2
    else:
        blocker = tmp_path / "block-yaml"
        blocker.mkdir()
        (blocker / "yaml.py").write_text("raise ImportError('blocked for test')\n")
        scratch["env"]["PYTHONPATH"] = str(blocker)
    scratch["tag"](CLEAN_MESSAGE)
    result = scratch["publish"]("--yes")
    output = result.stdout + result.stderr
    assert result.returncode == 2, output
    assert "could not run" in output
    assert "fails the secret scan" not in output
    assert scratch["mirror_refs"]() == []


def test_repo_config_canary_in_tag_message_is_refused(scratch):
    """Use this repo's own scan config, when there is one, with its first forbidden string."""
    if not CONSUMER_CONFIG.is_file():
        pytest.skip("no consumer .publish-secrets-scan.yml (running in the toolkit)")
    cfg = yaml.safe_load(CONSUMER_CONFIG.read_text())
    strings = [s for s in (cfg.get("forbidden_strings") or []) if isinstance(s, str) and len(s) >= 3]
    if not strings:
        pytest.skip("consumer config has no forbidden_strings")
    scratch["write_config"](cfg)

    scratch["tag"](CLEAN_MESSAGE)
    clean = scratch["publish"]("--dry-run")
    assert clean.returncode == 0, "clean control failed under the repo config:\n" + clean.stdout + clean.stderr

    scratch["tag"](f"v0.0.1\n\nNotes mention {strings[0]} here.\n")
    result = scratch["publish"]("--dry-run")
    output = result.stdout + result.stderr
    assert result.returncode == 1, "repo canary in the tag message was not refused"
    assert "fails the secret scan" in output
    assert "Cloning to staging dir" not in output
    assert strings[0] not in output, "the matched text was printed"


# ── Scanner --message-file mode ──────────────────────────────────────────────

def _scan_message(tmp_path, text, *extra, cfg=None):
    config = tmp_path / "cfg.yml"
    config.write_text(yaml.safe_dump(cfg or _config()))
    msg = tmp_path / "msg.txt"
    msg.write_text(text)
    return subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit
        ["python3", str(SCANNER), "--config", str(config), "--message-file", str(msg), *extra],
        capture_output=True, text=True,
    )


def test_message_mode_output_has_no_matched_text(tmp_path):
    result = _scan_message(tmp_path, f"a {CANARY_STRING}\nb {PATTERN_SAMPLE}\nc {DIGEST_TOKEN}\n")
    assert result.returncode == 1
    data = json.loads(result.stdout)
    assert data["clean"] is False
    assert {f["rule"] for f in data["findings"]} >= {"forbidden_strings[1]", "synthetic_ticket"}
    for f in data["findings"]:
        assert set(f) == {"line", "rule", "severity"}
    for secret in (CANARY_STRING, PATTERN_SAMPLE, DIGEST_TOKEN):
        assert secret not in result.stdout + result.stderr


def test_message_mode_has_no_size_skip(tmp_path):
    text = ("x" * 99 + "\n") * 60000 + f"{CANARY_STRING}\n"  # ~6 MB, over the tree-scan cap
    result = _scan_message(tmp_path, text)
    assert result.returncode == 1, result.stdout + result.stderr


def test_message_mode_clean_exits_0(tmp_path):
    result = _scan_message(tmp_path, CLEAN_MESSAGE)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == {"clean": True, "findings": []}


def test_message_mode_rejects_allow_finding(tmp_path):
    result = _scan_message(tmp_path, CLEAN_MESSAGE, "--allow-finding", "x:y:1")
    assert result.returncode == 2


def test_message_mode_unreadable_file_exits_2(tmp_path):
    config = tmp_path / "cfg.yml"
    config.write_text(yaml.safe_dump(_config()))
    result = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit
        ["python3", str(SCANNER), "--config", str(config), "--message-file", str(tmp_path / "absent.txt")],
        capture_output=True, text=True,
    )
    assert result.returncode == 2


def test_root_and_message_file_are_exclusive(tmp_path):
    result = _scan_message(tmp_path, CLEAN_MESSAGE, "--root", str(tmp_path))
    assert result.returncode == 2
