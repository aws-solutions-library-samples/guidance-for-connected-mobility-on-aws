"""check_python_scripts: a campaign's python scripts must exist in the scripts bucket (spec p481 D5).

Mutants caught: any ClientError treated as present (test_403_reraises); missing key treated as present
(test_missing_404_refused).
"""
from __future__ import annotations

import os
import sys

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

LAMBDA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lambda"))
if LAMBDA_DIR not in sys.path:
    sys.path.insert(0, LAMBDA_DIR)

from campaign_scripts import check_python_scripts  # noqa: E402

_BUCKET = "cms-test-campaign-scripts-us-west-2-123456789012"
_OWNER = "123456789012"
_REFS = [("scripts/door-count/", "rising_edge_count"), ("scripts/a/", "m")]


@pytest.fixture()
def s3():
    client = boto3.client("s3", region_name="us-west-2",
                          aws_access_key_id="testing", aws_secret_access_key="testing")
    with Stubber(client) as stub:
        yield client, stub
        stub.assert_no_pending_responses()


def _head(stub, key):
    stub.add_response("head_object", {"ContentLength": 10},
                      {"Bucket": _BUCKET, "Key": key, "ExpectedBucketOwner": _OWNER})


def test_all_exist_returns_none(s3):
    client, stub = s3
    _head(stub, "scripts/door-count/rising_edge_count.py")
    _head(stub, "scripts/a/m.py")
    assert check_python_scripts(_REFS, s3=client, bucket=_BUCKET, owner=_OWNER) is None


@pytest.mark.parametrize("code", ["404", "NoSuchKey", "NotFound"])
def test_missing_404_refused(s3, code):
    client, stub = s3
    _head(stub, "scripts/door-count/rising_edge_count.py")
    stub.add_client_error("head_object", service_error_code=code, http_status_code=404,
                          expected_params={"Bucket": _BUCKET, "Key": "scripts/a/m.py",
                                           "ExpectedBucketOwner": _OWNER})
    result = check_python_scripts(_REFS, s3=client, bucket=_BUCKET, owner=_OWNER)
    assert result is not None
    code_out, msg = result
    assert code_out == "CONDITION_PYTHON_SCRIPT_MISSING"
    assert "scripts/a/m.py" in msg


def test_403_reraises(s3):
    client, stub = s3
    stub.add_client_error("head_object", service_error_code="403", http_status_code=403,
                          expected_params={"Bucket": _BUCKET, "Key": "scripts/door-count/rising_edge_count.py",
                                           "ExpectedBucketOwner": _OWNER})
    with pytest.raises(ClientError):
        check_python_scripts(_REFS, s3=client, bucket=_BUCKET, owner=_OWNER)


@pytest.mark.parametrize("bucket,owner", [(None, _OWNER), ("", _OWNER), (_BUCKET, None), (_BUCKET, "")])
def test_no_bucket_or_owner_refused_without_call(s3, bucket, owner):
    client, _stub = s3  # no responses queued: any S3 call raises
    assert check_python_scripts(_REFS, s3=client, bucket=bucket, owner=owner) == (
        "FEATURE_PYTHON_FUNCTION", "no campaign scripts bucket (or its owner) is configured")


@pytest.mark.parametrize("bucket", [None, _BUCKET])
def test_empty_refs_makes_no_call(s3, bucket):
    client, _stub = s3
    assert check_python_scripts([], s3=client, bucket=bucket, owner=_OWNER) is None
