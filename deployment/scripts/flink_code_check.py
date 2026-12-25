#!/usr/bin/env python3
"""Pre-deploy check: per Managed Flink app, the code a deploy will run against the code it runs now (read-only).

Spec .kiro/specs/2026-12-21-flink-code-pins/. Run on a synthesized assembly before `cdk deploy --app <assembly>`:

  flink_code_check.py --assembly cdk.out.x --stack cms-staging-flink [--stack ...] --region us-west-2
                      [--allow-change cms-staging-flink-trip-processor,...]

For every AWS::KinesisAnalyticsV2::Application in each stack's template:
  NOT-UPDATED        its properties equal the deployed template's, so CloudFormation won't update it
  NEW                no live app of that name (a first deploy)
  RESTART-SAME-CODE  CloudFormation updates it (Managed Flink restarts it) but the planned bytes equal its CodeMD5
  CODE-CHANGE        the planned bytes differ, or can't be shown equal; refused unless named in --allow-change
  REFUSE             a pinned object version that doesn't exist, or a location the check can't resolve
Planned bytes: a pinned version's ETag (a single-part upload's ETag is its MD5); when the ETag doesn't show the bytes
equal (a multipart upload), the object is downloaded and hashed (same key and version also matches); unpinned, the
key's newest, and when this assembly uploads that key, the upload too: both must be the live bytes. ROLLBACK-EXPOSURE
lines (informational) name updated apps a failed deploy's rollback could move to other bytes.
The check guards against operator error (an unplanned code move), not tampering: it compares MD5s, the only hash
Managed Flink exposes, so it can't stand against someone who can write the JAR bucket and deploy.
Exit 1 on any refused app. The RESTART lines are the apps to stop with a snapshot before the deploy.

  flink_code_check.py --verify-live --stage staging --region us-west-2

compares every app in the pins file (config/flink_code_pins/<stage>-<region>.json) with live key, version and CodeMD5.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from stacks import flink_code_pins  # noqa: E402

APP_TYPE = "AWS::KinesisAnalyticsV2::Application"
BUCKET_DEPLOYMENT_TYPE = "Custom::CDKBucketDeployment"
JAR_NAME = Path(flink_code_pins.SHARED_JAR_KEY).name


class Unresolvable(Exception):
    pass


@dataclass
class Result:
    stack: str
    app: str
    verdict: str
    detail: str
    allowed: bool = False
    rollback: str = ""  # for an updated app: what a rollback to the deployed template would load

    @property
    def refused(self) -> bool:
        return self.verdict == "REFUSE" or (self.verdict == "CODE-CHANGE" and not self.allowed)


def _md5_file(path: Path) -> str:
    h = hashlib.md5()  # noqa: S324 - comparing with S3 ETag / Managed Flink CodeMD5, not a security use
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class Live:
    """The AWS reads the check makes; one place, so tests can replace it."""

    def __init__(self, session):
        self.kda = session.client("kinesisanalyticsv2")
        self.s3 = session.client("s3")
        self.cfn = session.client("cloudformation")
        self._exports = None
        self._md5_cache: dict = {}

    def export(self, name: str) -> str:
        if self._exports is None:
            self._exports, kw = {}, {}
            while True:
                page = self.cfn.list_exports(**kw)
                self._exports.update({e["Name"]: e["Value"] for e in page.get("Exports", [])})
                if not page.get("NextToken"):
                    break
                kw["NextToken"] = page["NextToken"]
        if name not in self._exports:
            raise Unresolvable(f"no export {name}")
        return self._exports[name]

    def physical_id(self, stack: str, logical_id: str) -> str:
        r = self.cfn.describe_stack_resource(StackName=stack, LogicalResourceId=logical_id)
        return r["StackResourceDetail"]["PhysicalResourceId"]

    def deployed_template(self, stack: str) -> dict | None:
        try:
            body = self.cfn.get_template(StackName=stack, TemplateStage="Original")["TemplateBody"]
        except self.cfn.exceptions.ClientError as exc:
            if "does not exist" in str(exc):
                return None
            raise
        return json.loads(body) if isinstance(body, str) else body

    def app_code(self, name: str) -> dict | None:
        try:
            d = self.kda.describe_application(ApplicationName=name)["ApplicationDetail"]
        except self.kda.exceptions.ResourceNotFoundException:
            return None
        c = d["ApplicationConfigurationDescription"]["ApplicationCodeConfigurationDescription"]["CodeContentDescription"]
        loc = c.get("S3ApplicationCodeLocationDescription") or {}
        return {"bucket": loc.get("BucketARN", "").split(":::")[-1], "key": loc.get("FileKey"),
                "version": loc.get("ObjectVersion"), "md5": c.get("CodeMD5")}

    def etag(self, bucket: str, key: str, version: str | None) -> str | None:
        """ETag of one version (newest when version is None); None when it doesn't exist or is a delete marker."""
        kw = {"Bucket": bucket, "Key": key, **({"VersionId": version} if version else {})}
        try:
            return self.s3.head_object(**kw)["ETag"].strip('"')
        except self.s3.exceptions.ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in ("404", "NoSuchKey", "NoSuchVersion", "405", "MethodNotAllowed", "400"):
                return None
            raise

    def object_md5(self, bucket: str, key: str, version: str | None) -> str | None:
        """MD5 of one version's bytes (newest when version is None), by downloading it; None when it doesn't exist.

        Used only when the ETag can't show the bytes equal (a multipart upload's ETag is not an MD5). The newest is
        read by the version ID a HEAD returns, so a concurrent upload can't mix two objects. Cached per version."""
        if version is None:
            try:
                version = self.s3.head_object(Bucket=bucket, Key=key).get("VersionId")
            except self.s3.exceptions.ClientError:
                return None
            if not version:  # an unversioned bucket: no version to pin the download to, so don't judge
                return None
        cache, ck = self._md5_cache, (bucket, key, version)
        if ck not in cache:
            kw = {"Bucket": bucket, "Key": key, "VersionId": version}  # "null" too: never fall back to the newest
            try:
                body = self.s3.get_object(**kw)["Body"]
            except self.s3.exceptions.ClientError:
                return None
            h = hashlib.md5()  # noqa: S324 - comparing with Managed Flink CodeMD5, not a security use
            for chunk in iter(lambda: body.read(1 << 20), b""):
                h.update(chunk)
            cache[ck] = h.hexdigest()
        return cache[ck]


def _bytes_are(live: "Live", bucket: str, key: str, version: str | None, md5: str) -> bool:
    """True when the object version (newest when None) holds the bytes whose MD5 is md5.

    A single-part ETag equal to md5 shows it without a download. Otherwise (a multipart ETag, or an ETag that isn't
    the MD5) the object is downloaded and hashed, so a fresh stage's unpinned apps, whose shared key's newest is a
    multipart upload, aren't refused when their bytes are unchanged (CMS v0.6.1 S8 step 4)."""
    etag = live.etag(bucket, key, version)
    if etag is None:
        return False
    if etag == md5:
        return True
    return live.object_md5(bucket, key, version) == md5


def _resolve(value, stack: str, live: Live) -> str:
    """A string, or the intrinsics these templates use for the JAR location."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and len(value) == 1:
        (fn, arg), = value.items()
        if fn == "Fn::ImportValue" and isinstance(arg, str):
            return live.export(arg)
        if fn == "Fn::GetAtt" and isinstance(arg, list) and len(arg) == 2 and arg[1] == "Arn":
            return f"arn:aws:s3:::{live.physical_id(stack, arg[0])}"
        if fn == "Ref" and isinstance(arg, str):
            return live.physical_id(stack, arg)
        if fn == "Fn::Join" and isinstance(arg, list) and len(arg) == 2 and isinstance(arg[1], list):
            return str(arg[0]).join(_resolve(p, stack, live) for p in arg[1])
    raise Unresolvable(f"can't resolve {json.dumps(value)[:120]}")


def uploaded_jar_md5(assembly: Path, template: dict) -> str | None:
    """MD5 of the Flink JAR zip this stack's BucketDeployment uploads, if it has one."""
    if not any(r.get("Type") == BUCKET_DEPLOYMENT_TYPE for r in template.get("Resources", {}).values()):
        return None
    hits = sorted(assembly.glob(f"asset.*/{JAR_NAME}"))
    if len(hits) > 1:
        sums = {_md5_file(h) for h in hits}
        if len(sums) > 1:
            raise Unresolvable(f"assembly has {len(hits)} different {JAR_NAME} assets")
    return _md5_file(hits[0]) if hits else None


def check_stack(assembly: Path, stack: str, live: Live, allow: set[str]) -> list[Result]:
    tpath = assembly / f"{stack}.template.json"
    if not tpath.is_file():
        raise SystemExit(f"no {tpath.name} in {assembly}")
    template = json.loads(tpath.read_text())
    deployed = live.deployed_template(stack) or {}
    deployed_res = deployed.get("Resources", {})
    results = []
    try:
        stack_upload = uploaded_jar_md5(assembly, template)
    except Unresolvable as exc:
        stack_upload, upload_error = None, str(exc)
    else:
        upload_error = None
    # A changed BucketDeployment is rolled back too, re-uploading the previous asset to the key (review c2 S1).
    upload_changes = any(
        r.get("Type") == BUCKET_DEPLOYMENT_TYPE and deployed_res.get(lid, {}).get("Properties") != r.get("Properties")
        for lid, r in template.get("Resources", {}).items())
    for lid, res in sorted(template.get("Resources", {}).items()):
        if res.get("Type") != APP_TYPE:
            continue
        props = res.get("Properties", {})
        name = props.get("ApplicationName")
        if not isinstance(name, str):
            results.append(Result(stack, lid, "REFUSE", "ApplicationName is not a literal"))
            continue
        allowed = name in allow
        current = live.app_code(name)
        if current is None:
            results.append(Result(stack, name, "NEW", "no live app", allowed))
            continue
        before = deployed_res.get(lid, {})
        if before.get("Type") == APP_TYPE and before.get("Properties") == props:
            results.append(Result(stack, name, "NOT-UPDATED", "properties equal the deployed template's", allowed))
            continue
        try:
            bucket, key, version = _location(props, stack, live)
        except (KeyError, Unresolvable) as exc:
            results.append(Result(stack, name, "REFUSE", f"code location: {exc}", allowed))
            continue
        if upload_error:
            results.append(Result(stack, name, "REFUSE", upload_error, allowed))
            continue
        uploaded = stack_upload if key == flink_code_pins.SHARED_JAR_KEY else None
        now = f"{current['key']}@{current['version'] or 'newest'} md5 {current['md5']}"
        if version is not None:
            etag = live.etag(bucket, key, version)
            if etag is None:
                results.append(Result(stack, name, "REFUSE", f"pinned {key}@{version} does not exist", allowed))
                continue
            same = (bucket == current["bucket"] and key == current["key"] and version == current["version"]) or (
                _bytes_are(live, bucket, key, version, current["md5"]))
            planned = f"{key}@{version} etag {etag}"
        else:
            # Unpinned: the app gets the key's newest when CloudFormation updates it. That is this deploy's upload only
            # if the upload runs (its asset changed) and finishes first (only some apps depend on it), so both the
            # upload and the current newest must be the live bytes (review c1 W1).
            newest = live.etag(bucket, key, None)
            same = (newest is not None and uploaded in (None, current["md5"])
                    and _bytes_are(live, bucket, key, None, current["md5"]))
            planned = f"{key}@UNPINNED newest {newest}" + (f", upload {uploaded}" if uploaded else "")
        verdict = "RESTART-SAME-CODE" if same else "CODE-CHANGE"
        results.append(Result(stack, name, verdict, f"planned {planned}; live {now}", allowed,
                              rollback=_rollback(before, stack, live, current, stack_upload, upload_changes)))
    return results


def _location(props: dict, stack: str, live: "Live") -> tuple[str, str, str | None]:
    loc = props["ApplicationConfiguration"]["ApplicationCodeConfiguration"]["CodeContent"]["S3ContentLocation"]
    bucket = _resolve(loc["BucketARN"], stack, live).split(":::")[-1]
    key = _resolve(loc["FileKey"], stack, live)
    version = loc.get("ObjectVersion")
    return bucket, key, (_resolve(version, stack, live) if version is not None else None)


def _rollback(before: dict, stack: str, live: "Live", current: dict, uploaded: str | None,
              upload_changes: bool = False) -> str:
    """What a failed update's rollback (to the deployed template) would load for this app: 'same' or the difference.

    Informational. An unpinned deployed location on the shared key loads its newest at rollback time: the current
    newest, this deploy's upload, or (when the BucketDeployment itself changes and is rolled back) the previous asset."""
    if before.get("Type") != APP_TYPE:
        return "n/a (not in the deployed template)"
    try:
        bucket, key, version = _location(before["Properties"], stack, live)
    except (KeyError, Unresolvable) as exc:
        return f"UNKNOWN ({exc})"
    if version is not None:
        etag = live.etag(bucket, key, version)
        if (bucket, key, version) == (current["bucket"], current["key"], current["version"]) or (
                _bytes_are(live, bucket, key, version, current["md5"])):
            return "same"
        return f"DIFFERENT ({key}@{version} etag {etag})"
    if upload_changes and key == flink_code_pins.SHARED_JAR_KEY:
        return f"UNKNOWN ({key}@newest; the JAR upload changes in this deploy)"
    newest_same = _bytes_are(live, bucket, key, None, current["md5"])
    candidates = {current["md5"] if newest_same else live.etag(bucket, key, None)}
    if uploaded is not None and key == flink_code_pins.SHARED_JAR_KEY:
        candidates.add(uploaded)
    if candidates == {current["md5"]}:
        return "same"
    return f"DIFFERENT ({key}@newest, md5 {' or '.join(sorted(str(c) for c in candidates))})"


def verify_live(pins: dict, live: Live) -> list[str]:
    errors = []
    for name, pin in sorted(pins.items()):
        cur = live.app_code(name)
        if cur is None:
            errors.append(f"{name}: no live app")
        elif (cur["key"], cur["version"], cur["md5"]) != (pin.key, pin.version, pin.md5):
            errors.append(f"{name}: live {cur['key']}@{cur['version']} md5 {cur['md5']} != pin "
                          f"{pin.key}@{pin.version} md5 {pin.md5}")
        else:
            print(f"OK  {name}: {pin.key}@{pin.version} md5 {pin.md5}")
    return errors


def main(argv=None, live_factory=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--assembly", type=Path)
    ap.add_argument("--stack", action="append", default=[])
    ap.add_argument("--allow-change", default="", help="comma-separated app names whose code may change")
    ap.add_argument("--verify-live", action="store_true")
    ap.add_argument("--stage")
    ap.add_argument("--region", required=True)
    ap.add_argument("--profile")
    a = ap.parse_args(argv)
    if live_factory is None:
        import boto3
        live = Live(boto3.Session(profile_name=a.profile, region_name=a.region))
    else:
        live = live_factory()

    if a.verify_live:
        if not a.stage:
            ap.error("--verify-live needs --stage")
        pins = flink_code_pins.load(a.stage, a.region)
        if pins is None:
            print(f"no pins file {flink_code_pins.pins_path(a.stage, a.region)}", file=sys.stderr)
            return 1
        errors = verify_live(pins, live)
        for e in errors:
            print(f"DIFF {e}")
        print(f"verify-live: {len(pins) - len(errors)}/{len(pins)} apps match their pins")
        return 1 if errors else 0

    if not a.assembly or not a.stack:
        ap.error("--assembly and at least one --stack are required")
    allow = {s.strip() for s in a.allow_change.split(",") if s.strip()}
    results = []
    for stack in a.stack:
        results += check_stack(a.assembly, stack, live, allow)
    unknown = allow - {r.app for r in results}
    for r in results:
        mark = " (allowed)" if r.verdict == "CODE-CHANGE" and r.allowed else ""
        print(f"{r.verdict:<18} {r.stack} {r.app}: {r.detail}{mark}")
    restarts = [r.app for r in results if r.verdict in ("RESTART-SAME-CODE", "CODE-CHANGE") and not r.refused]
    print(f"restarts ({len(restarts)}): {', '.join(restarts) or 'none'}")
    exposed = [r for r in results if r.rollback.startswith(("DIFFERENT", "UNKNOWN"))]
    for r in exposed:
        print(f"ROLLBACK-EXPOSURE  {r.app}: a rollback of this deploy would load {r.rollback}")
    if exposed:
        print(f"rollback exposure ({len(exposed)}): stop these apps before the deploy, and after any rollback restore "
              "each from the pins file (update-application ObjectVersionUpdate) before starting it")
    if unknown:
        print(f"REFUSE --allow-change names no app in these stacks: {', '.join(sorted(unknown))}")
        return 1
    refused = [r for r in results if r.refused]
    if refused:
        print(f"REFUSED: {len(refused)} app(s) would change code without a plan: "
              + ", ".join(r.app for r in refused))
        print("Pin them in config/flink_code_pins/ (scripts/flink_code_pins_record.py), or name a planned change "
              "with --allow-change / FLINK_ALLOW_CODE_CHANGE.")
        return 1
    print(f"flink-code-check: PASS ({len(results)} apps)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
