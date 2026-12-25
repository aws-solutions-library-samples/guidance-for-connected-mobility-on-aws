"""upload_campaign_script.py checks (spec 2026-12-23-fwe-python-custom-functions D7)."""
from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_SCRIPTS.parent))

import upload_campaign_script as u  # noqa: E402

_OK = "def invoke(level):\n    return bool(level)\n"


def _write(tmp_path: Path, name: str, text: str) -> Path:
    p = tmp_path / name
    p.write_text(text)
    return p


def test_ok_script_gives_key_under_scripts(tmp_path):
    key, body = u.check_script("door-count", _write(tmp_path, "rising_edge_count.py", _OK))
    assert key == "scripts/door-count/rising_edge_count.py"
    assert body == _OK.encode()


@pytest.mark.parametrize("name", ["", "Door", "../x", "a/b", "-a", "a" * 64, "s3:x"])
def test_bad_name_refused(tmp_path, name):
    with pytest.raises(ValueError, match="--name"):
        u.check_script(name, _write(tmp_path, "m.py", _OK))


@pytest.mark.parametrize("fname", ["1bad.py", "a.b.py", "m.txt", "m"])
def test_bad_module_file_refused(tmp_path, fname):
    with pytest.raises(ValueError, match="module"):
        u.check_script("a", _write(tmp_path, fname, _OK))


def test_syntax_error_refused(tmp_path):
    with pytest.raises(ValueError, match="syntax error"):
        u.check_script("a", _write(tmp_path, "m.py", "def invoke(:\n"))


def test_missing_invoke_refused(tmp_path):
    with pytest.raises(ValueError, match="invoke"):
        u.check_script("a", _write(tmp_path, "m.py", "def other():\n    return 1\n"))


def test_size_cap(tmp_path):
    big = _OK + "#" * (u.MAX_BYTES - len(_OK) + 1)
    with pytest.raises(ValueError, match="limit"):
        u.check_script("a", _write(tmp_path, "m.py", big))
    u.check_script("a", _write(tmp_path, "m.py", _OK + "#" * (u.MAX_BYTES - len(_OK))))


def test_bad_file_exits_2_before_any_aws_call(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "boto3", None)  # importing boto3 would raise
    assert u.main(["--stage", "staging", "--name", "a", "--file", str(_write(tmp_path, "m.py", "x ="))]) == 2


def test_name_rules_match_the_api_prefix_rule():
    """A name the script accepts is exactly a prefix the API accepts: scripts/<name>/."""
    import re
    api_prefix = re.compile(r"scripts/[a-z0-9][a-z0-9-]{0,62}/")
    for name in ("a", "door-count", "a" * 63, "0-9"):
        assert u.NAME_RE.fullmatch(name) and api_prefix.fullmatch(f"scripts/{name}/")


def test_bucket_name_matches_the_stack():
    src = (_SCRIPTS.parent / "stacks" / "campaign_scripts.py").read_text()
    fns = [n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == "bucket_name"]
    ns: dict = {}
    exec(compile(ast.Module(body=fns, type_ignores=[]), "campaign_scripts.py", "exec"), ns)  # noqa: S102
    for args in (("staging", "us-west-2", "123456789012"), ("dev", "ap-northeast-1", "123456789012")):
        assert u.bucket_name(*args) == ns["bucket_name"](*args)


# ── Security review c1 W1: uploads are create-only ──────────────────────────────────────────────────────────

class _FakeS3:
    def __init__(self, error=None):
        self.calls, self.error = [], error

    def put_object(self, **kw):
        self.calls.append(kw)
        if self.error:
            from botocore.exceptions import ClientError
            raise ClientError({"Error": {"Code": self.error}}, "PutObject")


class _FakeSession:
    def __init__(self, s3):
        self.region_name, self._s3 = "us-west-2", s3

    def client(self, name):
        if name == "sts":
            class _Sts:
                def get_caller_identity(self):
                    return {"Account": "123456789012"}
            return _Sts()
        return self._s3


def _run(tmp_path, monkeypatch, s3):
    import boto3
    monkeypatch.setattr(boto3, "Session", lambda **kw: _FakeSession(s3))
    return u.main(["--stage", "staging", "--name", "door-count", "--file", str(_write(tmp_path, "m.py", _OK))])


def test_upload_is_create_only_with_owner(tmp_path, monkeypatch):
    s3 = _FakeS3()
    assert _run(tmp_path, monkeypatch, s3) == 0
    (call,) = s3.calls
    assert call["IfNoneMatch"] == "*"
    assert call["ExpectedBucketOwner"] == "123456789012"
    assert call["Bucket"] == "cms-staging-campaign-scripts-us-west-2-123456789012"
    assert call["Key"] == "scripts/door-count/m.py"


@pytest.mark.parametrize("code", ["PreconditionFailed", "AccessDenied"])
def test_existing_or_denied_exits_1(tmp_path, monkeypatch, capsys, code):
    assert _run(tmp_path, monkeypatch, _FakeS3(code)) == 1
    assert "ERROR" in capsys.readouterr().err
