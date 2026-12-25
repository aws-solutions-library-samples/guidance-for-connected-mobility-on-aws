"""Per-app Flink code pins: the one place that says which JAR object each Managed Flink app runs.

Spec `.kiro/specs/2026-12-21-flink-code-pins/` (v0.6.1 S4). Every app on the Flink JAR bucket used to name the shared
key `jars/cms-telemetry-processor-1.0.0.zip` with no object version, so a CloudFormation update of any app moved it to
that key's newest object. The pins file names, per app, the key and S3 object version it runs; the flink, fleetwise
and OTA stacks put both into the app's template.

File: ``deployment/config/flink_code_pins/<stage>-<region>.json``::

    {"apps": {"cms-staging-flink-trip-processor":
                {"key": "jars/cms-telemetry-processor-1.0.0.zip", "version": "n3at...", "md5": "a7035930..."}}}

``md5`` is the ``CodeMD5`` the app should run; ``scripts/flink_code_check.py --verify-live`` compares it with live.
No file for a stage and Region means unpinned (a new deployment): the apps take the uploaded JAR, and
``scripts/flink_code_pins_record.py`` writes the file from the live apps afterwards. A file that exists but has no entry
for an app fails synth, so a new app can't ship unpinned next to pinned ones. One exception, ``for_stack``: a file
with no entry for any of the opt-in OTA stack's apps leaves that stack unpinned.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

PINS_DIR = Path(__file__).resolve().parent.parent / "config" / "flink_code_pins"
PINS_DIR_ENV = "CMS_FLINK_CODE_PINS_DIR"  # tests point this at a temp dir
SHARED_JAR_KEY = "jars/cms-telemetry-processor-1.0.0.zip"

# S3 version IDs are up to 1024 bytes of URL-safe characters; keys stay under jars/ so a pin can't name another
# prefix of the bucket (manifests, fwe-manifests/, anything an app role could read).
_VERSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,1024}$")
_KEY_RE = re.compile(r"^jars/[A-Za-z0-9._/-]+\.zip$")
_MD5_RE = re.compile(r"^[0-9a-f]{32}$")


class PinsError(ValueError):
    """The pins file is malformed or lacks an app."""


@dataclass(frozen=True)
class Pin:
    key: str
    version: str
    md5: str


def pins_path(stage: str, region: str) -> Path:
    return Path(os.environ.get(PINS_DIR_ENV) or PINS_DIR) / f"{stage}-{region}.json"


def parse(doc: dict, source: str = "<pins>") -> dict[str, Pin]:
    """Validate a pins document; returns app name → Pin."""
    apps = doc.get("apps") if isinstance(doc, dict) else None
    if not isinstance(apps, dict) or not apps:
        raise PinsError(f"{source}: needs a non-empty 'apps' object")
    out: dict[str, Pin] = {}
    for name, entry in apps.items():
        if not isinstance(entry, dict):
            raise PinsError(f"{source}: {name}: entry must be an object")
        key, version, md5 = entry.get("key"), entry.get("version"), entry.get("md5")
        if not isinstance(key, str) or not _KEY_RE.fullmatch(key) or ".." in key:
            raise PinsError(f"{source}: {name}: key {key!r} must be a .zip under jars/")
        if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
            raise PinsError(f"{source}: {name}: version {version!r} is not an S3 object version ID")
        if not isinstance(md5, str) or not _MD5_RE.fullmatch(md5):
            raise PinsError(f"{source}: {name}: md5 {md5!r} must be 32 lowercase hex characters")
        out[name] = Pin(key, version, md5)
    return out


def load(stage: str, region: str) -> dict[str, Pin] | None:
    """The stage's pins, or None when the stage and Region have no pins file."""
    path = pins_path(stage, region)
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise PinsError(f"{path}: not JSON ({exc})") from exc
    return parse(doc, str(path))


_CODE_PATH = "ApplicationConfiguration.ApplicationCodeConfiguration.CodeContent.S3ContentLocation"


def apply(scope, pins: dict[str, Pin] | None) -> list[str]:
    """Pin every Managed Flink app under ``scope`` (a stack) to its pins entry; returns the app names pinned.

    Walks the construct tree, so an app added to the stack later is covered without a change here: with a pins file,
    an app without an entry fails synth. Writes FileKey and ObjectVersion as property overrides on the L1 resource.
    """
    from aws_cdk import Token, aws_kinesisanalyticsv2 as kinesisanalytics

    if pins is None:
        return []
    pinned = []
    for node in scope.node.find_all():
        if not isinstance(node, kinesisanalytics.CfnApplication):
            continue
        name = node.application_name
        if not isinstance(name, str) or Token.is_unresolved(name):
            raise PinsError(f"{node.node.path}: application name must be a literal string to be pinned")
        key, version = location(pins, name, SHARED_JAR_KEY)
        node.add_property_override(f"{_CODE_PATH}.FileKey", key)
        node.add_property_override(f"{_CODE_PATH}.ObjectVersion", version)
        pinned.append(name)
    return pinned


def for_stack(pins: dict[str, Pin] | None, app_names) -> dict[str, Pin] | None:
    """The pins for one stack: None (unpinned) when the file names none of the stack's apps, else ``pins``.

    An opt-in stack that was never deployed (the OTA stack is not in ``deploy-all``) has no apps to record, so a stage's
    file has no entries for it; without this, every synth of the app would fail on that stack (issue
    2026-12-22-flink-pins-file-breaks-synth-without-ota). A stack with at least one pinned app still fails synth on a
    missing one, so a new app can't ship unpinned next to pinned ones. An unpinned live app is still checked at deploy
    time by scripts/flink_code_check.py.
    """
    if pins is None or not any(name in pins for name in app_names):
        return None
    return pins


def location(pins: dict[str, Pin] | None, app_name: str, default_key: str) -> tuple[str, str | None]:
    """(file_key, object_version) for one app's template.

    No pins → (default_key, None), the unpinned behaviour of a new deployment. Pins without this app → PinsError.
    """
    if pins is None:
        return default_key, None
    pin = pins.get(app_name)
    if pin is None:
        raise PinsError(
            f"Flink code pins have no entry for {app_name}. Every app on the Flink JAR bucket must be pinned once the "
            f"stage has a pins file: add it (scripts/flink_code_pins_record.py --app {app_name}) or remove the app."
        )
    return pin.key, pin.version
