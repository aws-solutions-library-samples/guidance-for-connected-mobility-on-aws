#!/usr/bin/env python3
"""Write config/flink_code_pins/<stage>-<region>.json from what the live Managed Flink apps run (read-only on AWS).

Spec .kiro/specs/2026-12-21-flink-code-pins/. For every app whose code is in the stage's Flink JAR bucket
(cms-<stage>-flink output FlinkJarBucketOutput) it records the key, the object version and the CodeMD5:
- the app names an ObjectVersion → that version;
- no ObjectVersion (it took the key's newest when it was last updated) → the version of that key whose ETag equals
  the app's CodeMD5, preferring one another app already runs, then the newest. A multipart upload's ETag is not an
  MD5, so when no ETag matches, the key's versions are downloaded and hashed (the ones another app runs first, then
  newest first, at most MAX_HASHED per key) until one holds the app's bytes. None → refused for that app; pin it by
  hand.

  flink_code_pins_record.py --stage staging --region us-west-2            # print the file
  flink_code_pins_record.py --stage staging --region us-west-2 --write    # write it
  flink_code_pins_record.py ... --app cms-staging-ota-sync --write        # update one entry, keep the others

Run it after an out-of-band code move (deploy-flink-fast, fw-processor-*-key, a hand update-application): the next
stack deploy's flink_code_check.py refuses until the file matches what you meant to run.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

import boto3

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from stacks import flink_code_pins  # noqa: E402


def jar_bucket(cfn, stage: str) -> str:
    outs = cfn.describe_stacks(StackName=f"cms-{stage}-flink")["Stacks"][0].get("Outputs", [])
    for o in outs:
        if o["OutputKey"] == "FlinkJarBucketOutput":
            return o["OutputValue"]
    raise SystemExit(f"cms-{stage}-flink has no FlinkJarBucketOutput")


def list_apps(kda) -> list[str]:
    names, kw = [], {}
    while True:
        page = kda.list_applications(**kw)
        names += [a["ApplicationName"] for a in page["ApplicationSummaries"]]
        if not page.get("NextToken"):
            return names
        kw["NextToken"] = page["NextToken"]


def code_of(kda, name: str) -> dict:
    d = kda.describe_application(ApplicationName=name)["ApplicationDetail"]
    c = d["ApplicationConfigurationDescription"]["ApplicationCodeConfigurationDescription"]["CodeContentDescription"]
    loc = c.get("S3ApplicationCodeLocationDescription") or {}
    return {"bucket": loc.get("BucketARN", "").split(":::")[-1], "key": loc.get("FileKey"),
            "version": loc.get("ObjectVersion"), "md5": c.get("CodeMD5")}


def versions(s3, bucket: str, key: str) -> list[dict]:
    """Every version of exactly this key (not the prefix's other keys), newest first."""
    out = []
    for page in s3.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=key):
        out += [v for v in page.get("Versions", []) if v["Key"] == key]
    return sorted(out, key=lambda v: v["LastModified"], reverse=True)


MAX_HASHED = 20  # versions downloaded per key when no ETag matches (the JAR is ~40 MB)


def version_md5(s3, bucket: str, key: str, version_id: str, cache: dict) -> str:
    """MD5 of one object version's bytes (a download), cached."""
    ck = (bucket, key, version_id)
    if ck not in cache:
        body = s3.get_object(Bucket=bucket, Key=key, VersionId=version_id)["Body"]
        h = hashlib.md5()  # noqa: S324 - comparing with Managed Flink CodeMD5, not a security use
        for chunk in iter(lambda: body.read(1 << 20), b""):
            h.update(chunk)
        cache[ck] = h.hexdigest()
    return cache[ck]


def record(kda, s3, bucket: str, only: str | None = None) -> tuple[dict, list[str]]:
    """(apps document, errors)."""
    on_bucket = {}
    for name in list_apps(kda):
        c = code_of(kda, name)
        if c["bucket"] == bucket:
            on_bucket[name] = c
    if only and only not in on_bucket:
        return {}, [f"{only}: not a live app on {bucket}"]
    # Versions any app on the bucket runs, so --app picks the same version a full record would.
    used = {c["version"] for c in on_bucket.values() if c["version"]}
    live = {n: c for n, c in on_bucket.items() if only is None or n == only}
    apps, errors, hashed = {}, [], {}
    for name, c in sorted(live.items()):
        version = c["version"]
        if not version:
            all_versions = versions(s3, bucket, c["key"])
            same = [v for v in all_versions if v["ETag"].strip('"') == c["md5"]]
            pick = [v for v in same if v["VersionId"] in used] or same
            if not pick:
                order = ([v for v in all_versions if v["VersionId"] in used]
                         + [v for v in all_versions if v["VersionId"] not in used])[:MAX_HASHED]
                hit = next((v for v in order
                            if version_md5(s3, bucket, c["key"], v["VersionId"], hashed) == c["md5"]), None)
                pick = [hit] if hit else []
            if not pick:
                errors.append(f"{name}: no version of {c['key']} holds CodeMD5 {c['md5']} (ETags and up to "
                              f"{MAX_HASHED} downloads checked); pin it by hand")
                continue
            version = pick[0]["VersionId"]
        apps[name] = {"key": c["key"], "version": version, "md5": c["md5"]}
    return apps, errors


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--stage", required=True)
    ap.add_argument("--region", required=True)
    ap.add_argument("--profile")
    ap.add_argument("--app", help="record only this app; with --write the other entries are kept")
    ap.add_argument("--write", action="store_true", help="write the pins file (default: print it)")
    a = ap.parse_args(argv)
    sess = boto3.Session(profile_name=a.profile, region_name=a.region)
    bucket = jar_bucket(sess.client("cloudformation"), a.stage)
    apps, errors = record(sess.client("kinesisanalyticsv2"), sess.client("s3"), bucket, a.app)
    for e in errors:
        print(f"ERROR: {e}", file=sys.stderr)
    if errors:
        return 1
    path = flink_code_pins.pins_path(a.stage, a.region)
    if a.app and path.is_file():
        doc = json.loads(path.read_text())
        doc["apps"].update(apps)
    else:
        doc = {"apps": apps}
    doc["apps"] = dict(sorted(doc["apps"].items()))
    flink_code_pins.parse(doc, str(path))  # same validation synth applies
    text = json.dumps(doc, indent=2) + "\n"
    if a.write:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        print(f"wrote {path} ({len(doc['apps'])} apps)", file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
