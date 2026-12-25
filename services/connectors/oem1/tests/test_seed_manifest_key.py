"""seed_manifest.py uploads to the key the OEM processor reads (issues/2026-12-13-oem1-seed-manifest-wrong-key/).

The key is read from the Java source and the CDK stack, so a change on either side that the seeder doesn't follow
fails here. Mutants: S3_KEY back to the bucket root, or a different OEM name: caught.
"""
import re
import sys
from pathlib import Path

_OEM1_DIR = Path(__file__).parent.parent
if str(_OEM1_DIR) not in sys.path:
    sys.path.insert(0, str(_OEM1_DIR))

_ROOT = _OEM1_DIR.parents[2]
_JAVA = _ROOT / "modules/flink/src/main/java/com/cms/telemetry/OEMTelemetryProcessor.java"
_STACK = _ROOT / "deployment/stacks/data_processing_stack.py"

import seed_manifest  # noqa: E402


def _reader_key(oem_source: str) -> str:
    src = _JAVA.read_text()
    m = re.search(r'String key = "([^"]*)" \+ oemSource \+ "([^"]*)";', src)
    assert m, "OEMTelemetryProcessor no longer builds its manifest key as \"<prefix>\" + oemSource + \"<suffix>\""
    return f"{m.group(1)}{oem_source}{m.group(2)}"


def test_seeder_key_is_the_readers_key():
    assert seed_manifest.S3_KEY == _reader_key("oem1")


def test_seeder_key_matches_the_stack_deployment_prefix():
    m = re.search(r"destination_key_prefix='([^']*)'", _STACK.read_text())
    assert m, "data_processing_stack.py has no manifests BucketDeployment prefix"
    assert seed_manifest.S3_KEY == m.group(1) + seed_manifest.MANIFEST_PATH.name


def test_seeder_uploads_the_file_the_stack_deploys():
    assert seed_manifest.MANIFEST_PATH.name == "oem1-transform.json"
    assert seed_manifest.MANIFEST_PATH.exists()
