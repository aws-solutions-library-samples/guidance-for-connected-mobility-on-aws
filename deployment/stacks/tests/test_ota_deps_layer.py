# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""OTA Lambda dependency layer (SDV OTA v1a Group 5): contents, ABI gate, wiring, and an import gate under
Python 3.12 from the stack's own staged assets.

The import gate runs the layer's pure-Python protobuf (``PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python``): the
layer's ``_message.abi3.so`` is Linux ELF and cannot load on this Mac. boto3/botocore come from the deployment venv
(pure Python), standing in for the Lambda runtime's copies. Loading the native protobuf build is a T5.6 live item.

Run (first run downloads three wheels from PyPI):
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_ota_deps_layer.py -v
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
for _dir in (str(_DEPLOYMENT), str(_HERE)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from stacks import _ota_deps_layer as layer  # noqa: E402
from stacks import ota_stack as ota  # noqa: E402

_ACCOUNT = "123456789012"  # AWS documentation placeholder
_CLUSTER_ARN = f"arn:aws:kafka:us-west-2:{_ACCOUNT}:cluster/cms-staging-msk/abcd-1234"
_PY312 = shutil.which("python3.12") or "/opt/homebrew/bin/python3.12"


@pytest.fixture(scope="module")
def site() -> Path:
    return Path(layer.bundle_ota_deps_layer()) / "python"


def test_layer_holds_exactly_the_pins_and_no_runtime_packages(site):
    for pkg in ("google/protobuf", "kafka", "aws_msk_iam_sasl_signer"):
        assert (site / pkg / "__init__.py").is_file(), pkg
    for absent in ("boto3", "botocore", "click", "bin", "s3transfer"):
        assert not (site / absent).exists(), f"{absent} must come from the Lambda runtime, not the layer"
    assert not list(site.rglob("*.pyc")), "host-compiled .pyc in the layer"
    layer.check_layer(site, layer.pins())


def test_a_cached_layer_with_bytecode_is_rebuilt_clean(site):
    stray = site / "kafka" / "__pycache__" / "stray.cpython-312.pyc"
    stray.parent.mkdir(exist_ok=True)
    stray.write_bytes(b"\0")
    with pytest.raises(RuntimeError, match="bytecode"):
        layer.check_layer(site, layer.pins())
    rebuilt = Path(layer.bundle_ota_deps_layer()) / "python"
    assert not list(rebuilt.rglob("*.pyc"))


def test_gate_refuses_a_host_built_extension(site, tmp_path):
    copy = tmp_path / "python"
    shutil.copytree(site, copy)
    (copy / "google" / "_upb" / "_message.cpython-314-darwin.so").write_bytes(b"\xcf\xfa\xed\xfe" + b"\0" * 16)
    with pytest.raises(RuntimeError, match="CPython 3.12"):
        layer.check_layer(copy, layer.pins())


def test_gate_refuses_a_non_linux_abi3_extension(site, tmp_path):
    copy = tmp_path / "python"
    shutil.copytree(site, copy)
    # A macOS arm64 wheel also names its extension _message.abi3.so.
    (copy / "google" / "_upb" / "_message.abi3.so").write_bytes(b"\xcf\xfa\xed\xfe\x0c\x00\x00\x01" + b"\0" * 12)
    with pytest.raises(RuntimeError, match="ELF"):
        layer.check_layer(copy, layer.pins())


def test_gate_refuses_a_version_other_than_the_pin(site):
    wrong = dict(layer.pins())
    wrong["protobuf"] = "6.33.5"
    with pytest.raises(RuntimeError, match="pins"):
        layer.check_layer(site, wrong)


def test_requirements_must_be_exact_pins(tmp_path):
    req = tmp_path / "requirements.txt"
    req.write_text("protobuf>=6.33.4\n")
    with pytest.raises(ValueError, match="exact pin"):
        layer.pins(req)


def _synth(**kw) -> dict:
    from aws_cdk import App, Environment
    from aws_cdk.assertions import Template

    if kw.get("msk_cluster_arn"):  # OtaStack refuses a cluster ARN without the MSK VPC
        kw.update(msk_vpc_id="vpc-0example0000000a", msk_security_group_id="sg-0example0000000a",
                  msk_subnet_ids=["subnet-0example000000a", "subnet-0example000000b"])
    stack = ota.OtaStack(App(), ota.stack_name("staging"), stage="staging",
                         env=Environment(account=_ACCOUNT, region="us-west-2"), **kw)
    return Template.from_stack(stack).to_json()


def test_both_lambdas_carry_the_layer_on_x86_64():
    tpl = _synth(msk_cluster_arn=_CLUSTER_ARN, critical_events_enabled=True)
    layers = {k: v for k, v in tpl["Resources"].items() if v["Type"] == "AWS::Lambda::LayerVersion"}
    assert len(layers) == 1
    (layer_id, res), = layers.items()
    assert res["Properties"]["CompatibleRuntimes"] == ["python3.12"]
    assert res["Properties"]["CompatibleArchitectures"] == ["x86_64"]
    fns = {v["Properties"]["FunctionName"]: v["Properties"]
           for v in tpl["Resources"].values() if v["Type"] == "AWS::Lambda::Function"
           and v["Properties"].get("FunctionName") in (ota.api_function_name("staging"),
                                                       ota.ce_forwarder_function_name("staging"))}
    assert len(fns) == 2
    for name, p in fns.items():
        assert p["Layers"] == [{"Ref": layer_id}], name
        assert p["Architectures"] == ["x86_64"], name
        assert p["Runtime"] == "python3.12", name


_GATE = r"""
import importlib.metadata, json, sys
layer, assets = sys.argv[1], sys.argv[2:]
import google.protobuf, kafka, aws_msk_iam_sasl_signer
from kafka import KafkaProducer
from aws_msk_iam_sasl_signer import MSKAuthTokenProvider
from google.protobuf.internal import api_implementation
import services.ota.api, services.ota.signing
from services.ota import ota_pb2
msg = ota_pb2.WaveAuthorization(campaign_id="c1", wave=1)
assert ota_pb2.WaveAuthorization.FromString(msg.SerializeToString()).campaign_id == "c1"
out = {"impl": api_implementation.Type(), "py": sys.version_info[:2],
       "files": {m.__name__: m.__file__ for m in (google.protobuf, kafka, aws_msk_iam_sasl_signer)},
       "signer_version": importlib.metadata.version("aws-msk-iam-sasl-signer-python")}
if len(assets) > 1:
    import services.ota_ce_forwarder.handler
    out["forwarder"] = services.ota_ce_forwarder.handler.__file__
print(json.dumps(out))
"""


@pytest.mark.parametrize("asset,packages", [("api", ("ota",)), ("ce_forwarder", ("ota", "ota_ce_forwarder"))])
def test_assets_import_under_python_312_with_the_layer(site, tmp_path, asset, packages):
    if not os.path.exists(_PY312):
        pytest.skip("python3.12 not installed; install it rather than trusting this skip")
    root = ota._stage_lambda_asset(asset, packages)  # the stack's own staging, not a copy
    venv_purelib = sysconfig.get_paths()["purelib"]
    args = [str(site), root] + ([root] if len(packages) > 1 else [])
    driver = tmp_path / "gate.py"
    driver.write_text(f"import sys\nsys.path[:0] = {json.dumps([str(site), root])}\n"
                      f"sys.path.append({json.dumps(venv_purelib)})\n" + _GATE)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION": "python",
           "AWS_SHARED_CREDENTIALS_FILE": "/dev/null", "AWS_CONFIG_FILE": "/dev/null",
           "AWS_EC2_METADATA_DISABLED": "true", "AWS_DEFAULT_REGION": "us-west-2"}
    r = subprocess.run([_PY312, "-I", "-S", "-B", str(driver), *args], cwd=tmp_path, env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-3000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["py"] == [3, 12] and out["impl"] == "python"
    for mod, path in out["files"].items():
        assert path.startswith(str(site)), f"{mod} loaded from {path}, not the layer"
    assert out["signer_version"] == layer.pins()["aws-msk-iam-sasl-signer-python"]
    if len(packages) > 1:
        assert out["forwarder"].startswith(root)
