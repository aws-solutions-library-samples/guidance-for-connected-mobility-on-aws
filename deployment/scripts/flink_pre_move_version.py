#!/usr/bin/env python3
"""Print the jars/ ObjectVersion a Managed Flink app ran before it moved to its own JAR key.

`make fw-processor-shared-key` uses it to check OBJECT_VERSION when the app runs an own-key object (VSS 6.1 review
p243 c6 W1): the rollback must go back to the exact shared-key version the app's snapshots came from, not to any
version that exists under jars/ (after a CDK upload the newest jars/ versions are a later build).

Reads the app's version history (list-application-versions, every page; describe-application-version, newest
first) and prints the ObjectVersion of the newest version whose FileKey is under jars/. Exit 1, printing nothing on
stdout, if there is none or that version has no ObjectVersion.
"""
import argparse
import sys

import boto3

SHARED_PREFIX = "jars/"


def _version_ids(kda, app):
    ids, kw = [], {"ApplicationName": app, "Limit": 50}
    while True:
        page = kda.list_application_versions(**kw)
        ids.extend(v["ApplicationVersionId"] for v in page.get("ApplicationVersionSummaries", []))
        if not page.get("NextToken"):
            return sorted(ids, reverse=True)
        kw["NextToken"] = page["NextToken"]


def pre_move_object_version(kda, app):
    for vid in _version_ids(kda, app):
        d = kda.describe_application_version(ApplicationName=app, ApplicationVersionId=vid)["ApplicationVersionDetail"]
        loc = (d.get("ApplicationConfigurationDescription", {}).get("ApplicationCodeConfigurationDescription", {})
               .get("CodeContentDescription", {}).get("S3ApplicationCodeLocationDescription", {}))
        if loc.get("FileKey", "").startswith(SHARED_PREFIX):
            return vid, loc.get("ObjectVersion")
    return None, None


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--app", required=True)
    p.add_argument("--region", required=True)
    p.add_argument("--profile", default="")
    a = p.parse_args(argv)
    kda = boto3.Session(profile_name=a.profile or None, region_name=a.region).client("kinesisanalyticsv2")
    vid, obj = pre_move_object_version(kda, a.app)
    if not obj:
        print(f"no version of {a.app} under {SHARED_PREFIX} with an ObjectVersion", file=sys.stderr)
        return 1
    print(f"{a.app} version {vid} ran {SHARED_PREFIX} ObjectVersion {obj}", file=sys.stderr)
    print(obj)
    return 0


if __name__ == "__main__":
    sys.exit(main())
