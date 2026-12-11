"""The FI unit suite can't reach AWS (conftest `_no_real_aws_calls`).

The endpoint is a `.invalid` host (RFC 6761: never resolves), so if the
guard is removed the call fails with a connection error instead of reaching
AWS, and the assertions below fail. Loopback endpoints pass the guard on
purpose, so they can't stand in for AWS here.
"""
import os

import boto3
import pytest

_DEAD_ENDPOINT = "https://real-aws-guard.invalid"


@pytest.mark.allow_blocked_aws_attempt
def test_a_request_reaching_botocore_http_is_refused():
    client = boto3.client("dynamodb", region_name="us-west-2", endpoint_url=_DEAD_ENDPOINT)
    # Matched by name: conftest's class can be imported under two module names.
    with pytest.raises(Exception) as exc_info:
        client.describe_table(TableName="cms-staging-storage-vehicles")
    assert type(exc_info.value).__name__ == "RealAwsCallBlocked", repr(exc_info.value)


def test_loopback_endpoints_pass_through():
    """Hermetic tests point clients at a dead local port and expect a
    connection error; the guard must not turn that into a refusal."""
    from botocore.config import Config
    from botocore.exceptions import EndpointConnectionError

    client = boto3.client("dynamodb", region_name="us-west-2", endpoint_url="http://127.0.0.1:1",
                          config=Config(retries={"total_max_attempts": 1}))
    with pytest.raises(EndpointConnectionError):
        client.describe_table(TableName="t")


def test_unit_tests_run_with_dummy_credentials():
    creds = boto3.session.Session().get_credentials()
    assert creds is not None
    frozen = creds.get_frozen_credentials()
    # Compared into booleans so a failing run can't print a real key id.
    dummy_key = frozen.access_key == "testing"
    dummy_secret = frozen.secret_key == "testing"
    assert dummy_key, "unit tests must run with the dummy access key"
    assert dummy_secret, "unit tests must run with the dummy secret key"
    assert frozen.token is None
    assert "AWS_PROFILE" not in os.environ



def test_a_swallowed_attempt_still_fails_the_test(tmp_path):
    """A handler that catches the refusal and returns its usual status must
    not hide the attempt: the guard fails the test at teardown."""
    import shutil
    import subprocess
    import sys

    shutil.copy(os.path.join(os.path.dirname(__file__), "conftest.py"), tmp_path / "conftest.py")
    (tmp_path / "test_inner.py").write_text(
        "import boto3\n"
        "def test_swallows():\n"
        "    c = boto3.client('dynamodb', region_name='us-west-2', endpoint_url='https://real-aws-guard.invalid')\n"
        "    try:\n"
        "        c.describe_table(TableName='t')\n"
        "    except Exception:\n"
        "        pass\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "LIVE_TESTS"}
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tmp_path)],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode != 0, out
    assert "tried to reach AWS" in out, out
