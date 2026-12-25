"""flink_pre_move_version.py (VSS 6.1 review p243 c6 W1).

Mutants (each caught): oldest jars/ version taken instead of the newest -> test_newest_jars_version_before_the_move;
one page only -> test_reads_every_page; any FileKey accepted -> test_own_key_versions_are_skipped.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import flink_pre_move_version as sut  # noqa: E402


class FakeKda:
    def __init__(self, versions, page=2):
        self.versions = versions  # {id: (file_key, object_version)}
        self.page = page

    def list_application_versions(self, ApplicationName, Limit, NextToken=None):
        ids = sorted(self.versions)
        start = int(NextToken or 0)
        out = {"ApplicationVersionSummaries": [{"ApplicationVersionId": i, "ApplicationStatus": "READY"}
                                               for i in ids[start:start + self.page]]}
        if start + self.page < len(ids):
            out["NextToken"] = str(start + self.page)
        return out

    def describe_application_version(self, ApplicationName, ApplicationVersionId):
        key, obj = self.versions[ApplicationVersionId]
        loc = {"FileKey": key}
        if obj:
            loc["ObjectVersion"] = obj
        return {"ApplicationVersionDetail": {"ApplicationConfigurationDescription": {
            "ApplicationCodeConfigurationDescription": {"CodeContentDescription": {
                "S3ApplicationCodeLocationDescription": loc}}}}}


J = "jars/cms-telemetry-processor-1.0.0.zip"
OWN = "fw-processor/abc/cms-telemetry-processor-1.0.0.zip"


def test_newest_jars_version_before_the_move():
    kda = FakeKda({54: (J, "old"), 55: (J, "older-but-newer"), 56: (J, "pre-move"), 57: (OWN, "own")})
    assert sut.pre_move_object_version(kda, "a") == (56, "pre-move")


def test_reads_every_page():
    kda = FakeKda({1: (J, "v1"), 2: (J, "v2"), 3: (J, "v3"), 4: (J, "v4"), 5: (OWN, "own")}, page=2)
    assert sut.pre_move_object_version(kda, "a") == (4, "v4")


def test_own_key_versions_are_skipped():
    kda = FakeKda({1: (J, "v1"), 2: (OWN, "own2"), 3: (OWN, "own3")})
    assert sut.pre_move_object_version(kda, "a") == (1, "v1")


def test_no_jars_version_gives_none():
    kda = FakeKda({1: (OWN, "own")})
    assert sut.pre_move_object_version(kda, "a") == (None, None)
