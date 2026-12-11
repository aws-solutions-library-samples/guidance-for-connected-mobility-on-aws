"""Synth guard: no CloudFormation template carries the Federate client secret, or any literal client_secret.

issues/2026-12-08-federate-secret-in-ui-template/. Before the fix, `cms-staging-ui` held the
Federate OIDC `client_secret` in plaintext in `AmazonFederateIdP` `ProviderDetails`, so
`cloudformation:GetTemplate`, the CDK assets bucket (130 template copies) and every local
`cdk.out` could read it. The template must carry a pinned Secrets Manager dynamic reference.

The staging app is synthesized once the way `make phase1` sets it up, plus a canary in
`FEDERATE_CLIENT_SECRET` (the variable the old code read the secret from, and the one a stale
operator shell can still carry). Then:

* the canary appears in no file of the cloud assembly (every template, tree.json, the
  manifests, the assets) and not in synth stdout/stderr;
* the IdP's `client_secret` is exactly the pinned `{{resolve:secretsmanager:...}}` string;
* no `client_secret`-named key anywhere in any template holds a literal.

A second synth with the canary and no `FEDERATE_OIDC_SECRET_ID` must refuse.

Each synth is a full `cdk synth` (about 3 minutes on a loaded laptop). Needs the build
outputs `cdk synth` needs (`modules/flink/target`, `modules/cms_ui/source/frontend/build`).

Run:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_federate_template_reference.py -v
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

import pytest

_DEPLOYMENT = Path(__file__).resolve().parents[2]

CANARY = "CANARYfederateSECRETvalue0123456789"
SECRET_ID = "test-federate-oidc-secret"
VERSION = "00000000-0000-4000-8000-0000000000fe"
EXPECTED_REF = (
    f"{{{{resolve:secretsmanager:{SECRET_ID}:SecretString:client_secret::{VERSION}}}}}"
)
_MAX_SCAN_BYTES = 50 * 1024 * 1024


def _staging_env(**overrides: str) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("FEDERATE_")}
    with open(_DEPLOYMENT / "config" / "staging.env") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.replace("_", "").isalnum():
                env[k] = v
    env["DEPLOYMENT_STAGE"] = "staging"
    env.update(overrides)
    return env


def _synth(env: dict, out_dir: str) -> subprocess.CompletedProcess:
    args = [
        "npx", "cdk", "synth", "cms-staging-ui", "--output", out_dir,
        "-c", f"uiCustomDomain={env.get('UI_CUSTOM_DOMAIN', '')}",
        "-c", f"uiCustomDomainCertArn={env.get('UI_CUSTOM_DOMAIN_CERT_ARN', '')}",
        "-c", f"uiCustomDomainRegion={env.get('UI_CUSTOM_DOMAIN_REGION', '') or 'us-west-2'}",
        "-c", "uiCustomDomainManageDns=false",
        "-c", "cms.allow_unauth_map_auth=true",
    ]
    return subprocess.run(
        args, cwd=str(_DEPLOYMENT), env=env, capture_output=True, text=True, timeout=1500
    )


def _files_containing(root: str, needle: bytes) -> list[str]:
    hits = []
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            path = os.path.join(dirpath, name)
            if os.path.islink(path) or os.path.getsize(path) > _MAX_SCAN_BYTES:
                continue
            with open(path, "rb") as fh:
                if needle in fh.read():
                    hits.append(os.path.relpath(path, root))
    return hits


def _client_secret_values(node, path=""):
    """Yield (path, value) for every dict key spelled like client_secret, at any depth."""
    if isinstance(node, dict):
        for k, v in node.items():
            here = f"{path}/{k}"
            if isinstance(k, str) and k.replace("_", "").replace("-", "").lower() == "clientsecret":
                yield here, v
            yield from _client_secret_values(v, here)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _client_secret_values(v, f"{path}[{i}]")


def _is_reference(value) -> bool:
    if isinstance(value, str):
        return value.startswith(("{{resolve:secretsmanager:", "{{resolve:ssm-secure:"))
    if isinstance(value, dict) and set(value) == {"Fn::Join"}:
        parts = value["Fn::Join"][1]
        first = next((p for p in parts if isinstance(p, str) and p), "")
        return first.startswith(("{{resolve:secretsmanager:", "{{resolve:ssm-secure:"))
    return False


@pytest.fixture(scope="module")
def assembly():
    env = _staging_env(
        FEDERATE_CLIENT_ID="test-client-id",
        FEDERATE_OIDC_SECRET_ID=SECRET_ID,
        FEDERATE_OIDC_SECRET_VERSION_ID=VERSION,
        FEDERATE_ISSUER="https://idp-integ.federate.amazon.com",
        FEDERATE_CLIENT_SECRET=CANARY,
    )
    with tempfile.TemporaryDirectory(prefix="cdkout-fedref-") as out_dir:
        proc = _synth(env, out_dir)
        if proc.returncode != 0:
            fd, log = tempfile.mkstemp(prefix="fedref-synth-fail-", suffix=".log")
            with os.fdopen(fd, "w") as fh:
                fh.write(proc.stdout + "\n--- stderr ---\n" + proc.stderr)
            noise = ("notice", "pip install", "deprecated", "[WARNING]", "WARNING: FEDERATE_")
            cause = "\n".join(ln for ln in proc.stderr.splitlines() if not any(n in ln for n in noise))
            pytest.fail(f"cdk synth failed (rc={proc.returncode}); full log {log}\n{cause[-2500:]}")
        templates = {
            str(p.relative_to(out_dir)): json.loads(p.read_text())
            for p in Path(out_dir).rglob("*.template.json")
        }
        yield {
            "files_with_canary": _files_containing(out_dir, CANARY.encode()),
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "templates": templates,
        }


class TestSynthOutputHoldsNoSecret:
    def test_canary_is_in_no_file_of_the_assembly(self, assembly):
        assert assembly["files_with_canary"] == [], (
            "FEDERATE_CLIENT_SECRET reached the synth output: "
            f"{assembly['files_with_canary']}"
        )

    def test_canary_is_not_printed(self, assembly):
        assert CANARY not in assembly["stdout"]
        assert CANARY not in assembly["stderr"]

    def test_the_app_synthesized_every_stage_stack(self, assembly):
        """Guards the scan against passing on a near-empty assembly."""
        assert "cms-staging-ui.template.json" in assembly["templates"]
        assert len(assembly["templates"]) >= 5, sorted(assembly["templates"])

    def test_federate_idp_references_the_pinned_secret(self, assembly):
        ui = assembly["templates"]["cms-staging-ui.template.json"]
        idps = [
            r["Properties"] for r in ui["Resources"].values()
            if r["Type"] == "AWS::Cognito::UserPoolIdentityProvider"
        ]
        assert len(idps) == 1, f"expected the AmazonFederate IdP, found {len(idps)}"
        details = idps[0]["ProviderDetails"]
        assert details["client_secret"] == EXPECTED_REF
        assert details["client_id"] == "test-client-id"

    def test_no_template_holds_a_literal_client_secret(self, assembly):
        found = [
            (name, path, value)
            for name, template in assembly["templates"].items()
            for path, value in _client_secret_values(template)
        ]
        assert found, "no client_secret key in any template: the IdP is missing, so this scan proves nothing"
        literals = [(n, p) for n, p, v in found if not _is_reference(v)]
        assert literals == [], f"literal client_secret in: {literals}"


def test_literal_secret_without_secret_id_refuses_synth():
    """`cognito-only` keeps the IdP guard out of the way, so only the refusal can fail synth."""
    env = _staging_env(
        FEDERATE_CLIENT_ID="test-client-id",
        FEDERATE_OIDC_SECRET_ID="",
        FEDERATE_CLIENT_SECRET=CANARY,
        CLIENT_EXTRA_IDPS="cognito-only",
    )
    with tempfile.TemporaryDirectory(prefix="cdkout-fedref-refuse-") as out_dir:
        proc = _synth(env, out_dir)
        leaked = _files_containing(out_dir, CANARY.encode())
    assert proc.returncode != 0, "synth accepted a literal FEDERATE_CLIENT_SECRET with no secret id"
    assert "FEDERATE_CLIENT_SECRET is set but FEDERATE_OIDC_SECRET_ID is not" in proc.stderr, (
        proc.stderr[-1500:]
    )
    assert leaked == [], leaked
    assert CANARY not in proc.stdout
