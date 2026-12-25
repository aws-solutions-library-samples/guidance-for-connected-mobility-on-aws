#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Print the MD5 (hex) of one S3 object version's bytes, by downloading it.

`make fw-processor-own-key` and `make fw-processor-shared-key` compare a jars/ object version with a Managed Flink
app's ``CodeMD5``. They compare the version's ETag first; a multipart upload's ETag (``<hex>-<parts>``) is not the
object's MD5, and CDK's BucketDeployment uploads the ~37 MB release JAR in parts, so on a fresh v0.5.x deployment no
ETag ever matched and the own-key move refused (v0.6.0 upgrade rehearsal, prompt 358). For such an ETag the recipes
call this script, which streams the version and hashes it.

CLI::

    s3_version_md5.py --bucket <b> --key <k> --version-id <v> [--region <r>] [--profile <p>]

Exit 0 with the hex MD5 on stdout; exit 1 (nothing on stdout) on any read error or a missing --version-id.
Read only: one GetObject.
"""
from __future__ import annotations

import argparse
import hashlib
import sys

import boto3

CHUNK = 1024 * 1024


def version_md5(s3, bucket: str, key: str, version_id: str) -> str:
    """MD5 hex of ``bucket/key`` at ``version_id`` (streamed, CHUNK at a time)."""
    body = s3.get_object(Bucket=bucket, Key=key, VersionId=version_id)["Body"]
    digest = hashlib.md5()  # noqa: S324 - compared with Managed Flink's CodeMD5, not a security use
    for chunk in iter(lambda: body.read(CHUNK), b""):
        digest.update(chunk)
    return digest.hexdigest()


def main(argv=None, s3=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--bucket", required=True)
    p.add_argument("--key", required=True)
    p.add_argument("--version-id", required=True)
    p.add_argument("--region")
    p.add_argument("--profile", default="")
    try:
        a = p.parse_args(argv)
    except SystemExit:
        return 1
    if not a.version_id.strip():
        print("ERROR: empty --version-id", file=sys.stderr)
        return 1
    try:
        if s3 is None:
            s3 = boto3.Session(profile_name=a.profile or None, region_name=a.region).client("s3")
        print(version_md5(s3, a.bucket, a.key, a.version_id))
    except Exception as exc:  # noqa: BLE001 - any failure means no MD5: the recipe refuses
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
