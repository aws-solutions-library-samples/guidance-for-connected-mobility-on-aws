"""Campaign python scripts must exist before a campaign naming them is saved (spec 2026-12-23 p481 D5).

FWE fetches ``<s3Prefix><module>.py`` from the campaign scripts bucket; a missing script makes the
condition evaluate to false on the car with nothing logged, so the API refuses it up front.
"""
from __future__ import annotations

from botocore.exceptions import ClientError

_MISSING_CODES = frozenset({"404", "NoSuchKey", "NotFound"})


def check_python_scripts(refs, *, s3, bucket, owner):
    """Return ``None`` when every ``<prefix><module>.py`` in *refs* exists in *bucket*, else ``(code, message)``.

    Parameters
    ----------
    refs:
        ``(s3Prefix, module)`` pairs from ``campaign_validation.python_script_refs``.
    s3:
        A boto3 S3 client.
    bucket:
        The campaign scripts bucket; empty or ``None`` with non-empty *refs* refuses with
        ``FEATURE_PYTHON_FUNCTION``.
    owner:
        Expected bucket owner account ID, passed as ``ExpectedBucketOwner``; required like *bucket*.

    Raises
    ------
    botocore.exceptions.ClientError
        For any S3 error other than a missing key (404 / NoSuchKey / NotFound).
    """
    refs = list(refs or [])
    if not refs:
        return None
    if not bucket or not owner:
        # Fail closed: without the owner the ExpectedBucketOwner check can't run.
        return ("FEATURE_PYTHON_FUNCTION", "no campaign scripts bucket (or its owner) is configured")
    for prefix, module in refs:
        key = f"{prefix}{module}.py"
        try:
            s3.head_object(Bucket=bucket, Key=key, ExpectedBucketOwner=owner)
        except ClientError as exc:
            if str(exc.response.get("Error", {}).get("Code", "")) in _MISSING_CODES:
                return ("CONDITION_PYTHON_SCRIPT_MISSING",
                        f"python script {key} does not exist in the campaign scripts bucket")
            raise
    return None
