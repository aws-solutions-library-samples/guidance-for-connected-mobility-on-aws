# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Guard: the frontend upload never carries a per-developer runtime config.

Issue: issues/2026-11-08-phase1-ships-per-developer-runtime-configs/

``make phase1`` published ``runtimeConfig.default.json`` and
``runtimeConfig.<user>-CMS.json`` on the public site (2026-10-02 and 2026-11-07):
Vite copies the gitignored files from ``public/`` into ``build/`` and
``FrontendDeployment``'s ``Source.asset`` uploaded the whole tree.

Both tests read what CDK actually STAGED for the upload (the ``asset.<hash>``
directories the BucketDeployment's ``SourceObjectKeys`` entries point at), not the
construct's arguments:

1. ``FRONTEND_ASSET_EXCLUDE`` applied through ``Source.asset`` drops every
   ``runtimeConfig.<name>.json`` and keeps ``runtimeConfig.json``, ``index.html``
   and nested assets (real CDK staging on a temp tree).
2. ``UIStack``'s own ``FrontendDeployment``, synthesized with a sentinel
   ``runtimeConfig.<name>.json`` in the build dir, uploads no such file, and its last
   source is the ``Source.json_data`` copy holding only ``runtimeConfig.json`` (the
   deployed config). Without a ``yarn build`` it uses a placeholder build dir holding
   only ``index.html``, removed afterwards.

Mutations checked when this was written (battery in the issue's summary.md): dropping
``exclude=`` from ``FrontendDeployment`` fails test 2; an empty exclude list or
``runtimeconfig.*.json`` (wrong case) fails both; ``*`` (everything) and
``runtimeConfig*.json`` (also drops ``runtimeConfig.json``) fail test 1; dropping the
``json_data`` source fails test 2.

Run from deployment/::
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_frontend_asset_excludes.py -v
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent      # deployment/stacks/tests/
_STACKS = _HERE.parent                         # deployment/stacks/
_DEPLOYMENT = _STACKS.parent                   # deployment/
_REPO_ROOT = _DEPLOYMENT.parent
_BUILD_DIR = _REPO_ROOT / "modules/cms_ui/source/frontend/build"

for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_STAGE = "staging"
_UI_STACK = f"cms-{_STAGE}-ui"

_PER_DEVELOPER = ("runtimeConfig.default.json", "runtimeConfig.someone-CMS.json")


def _staged_deployment_sources(assembly, stack_name: str, construct_id: str) -> list[Path]:
    """Directories CDK staged for each source of the BucketDeployment *construct_id*, in order."""
    template = assembly.get_stack_by_name(stack_name).template
    found = [
        res["Properties"]["SourceObjectKeys"]
        for logical_id, res in template["Resources"].items()
        if res.get("Type") == "Custom::CDKBucketDeployment"
        and logical_id.startswith(construct_id)
    ]
    assert len(found) == 1, f"expected one {construct_id} BucketDeployment, found {len(found)}"

    manifest_path = Path(assembly.directory) / f"{stack_name}.assets.json"
    manifest = json.loads(manifest_path.read_text())
    staged = []
    for object_key in found[0]:
        assert isinstance(object_key, str), f"unexpected SourceObjectKeys entry: {object_key!r}"
        paths = [
            entry["source"]["path"]
            for entry in manifest["files"].values()
            if any(d.get("objectKey") == object_key for d in entry["destinations"].values())
        ]
        assert len(paths) == 1, f"expected one staged asset for {object_key}, found {paths}"
        directory = Path(assembly.directory) / paths[0]
        assert directory.is_dir(), f"{directory} was not staged as a directory"
        staged.append(directory)
    return staged


def _files(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


def test_exclude_drops_per_developer_configs_and_keeps_the_rest(tmp_path):
    from aws_cdk import App, AssetStaging, Environment, Stack
    from aws_cdk import aws_s3 as s3
    from aws_cdk import aws_s3_deployment as s3deploy
    from stacks.ui_stack import FRONTEND_ASSET_EXCLUDE

    build = tmp_path / "build"
    (build / "assets").mkdir(parents=True)
    keep = {
        "index.html": "<html></html>",
        "runtimeConfig.json": "{}",
        "favicon.png": "png",
        "assets/index-abc123.js": "console.log(1)",
    }
    for name in (*keep, *_PER_DEVELOPER):
        (build / name).write_text(keep.get(name, '{"awsRegion": "us-east-1"}'))

    AssetStaging.clear_asset_hash_cache()
    app = App(outdir=str(tmp_path / "cdk.out"))
    stack = Stack(app, "ExcludeProbe", env=Environment(account=_ACCOUNT, region=_REGION))
    s3deploy.BucketDeployment(
        stack, "FrontendDeployment",
        sources=[s3deploy.Source.asset(str(build), exclude=list(FRONTEND_ASSET_EXCLUDE))],
        destination_bucket=s3.Bucket(stack, "Dest"),
    )
    [staged] = _staged_deployment_sources(app.synth(), "ExcludeProbe", "FrontendDeployment")

    assert _files(staged) == set(keep), f"staged {sorted(_files(staged))}"


def test_ui_stack_frontend_asset_has_no_per_developer_config(tmp_path, monkeypatch):
    from aws_cdk import App, AssetStaging, Environment
    from stacks.ui_stack import UIStack

    monkeypatch.setenv("DEPLOYMENT_STAGE", _STAGE)
    monkeypatch.setenv("DRIVER_SELF_GUARD_ENABLED", "true")
    created_build = not _BUILD_DIR.exists()
    created_index = False
    sentinel = _BUILD_DIR / "runtimeConfig.p358-sentinel-CMS.json"
    created_sentinel = False
    try:
        _BUILD_DIR.mkdir(parents=True, exist_ok=True)
        if not (_BUILD_DIR / "index.html").exists():
            (_BUILD_DIR / "index.html").write_text("<html></html>")
            created_index = True
        sentinel.write_text('{"awsRegion": "us-east-1"}')
        created_sentinel = True

        AssetStaging.clear_asset_hash_cache()
        app = App(outdir=str(tmp_path / "cdk.out"))
        UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        sources = _staged_deployment_sources(app.synth(), _UI_STACK, "FrontendDeployment")
    finally:
        if created_sentinel:
            sentinel.unlink(missing_ok=True)
        if created_build:
            shutil.rmtree(_BUILD_DIR, ignore_errors=True)
        elif created_index:
            (_BUILD_DIR / "index.html").unlink(missing_ok=True)

    assert len(sources) == 2, f"expected the build asset and json_data, got {len(sources)}"
    build_files, config_files = _files(sources[0]), _files(sources[-1])
    assert "index.html" in build_files
    leaked = sorted(f for f in build_files if Path(f).name.startswith("runtimeConfig.")
                    and Path(f).name != "runtimeConfig.json")
    assert leaked == [], f"per-developer runtime configs in the upload: {leaked}"
    # The deployed config is the json_data source, unpacked last so it wins.
    assert config_files == {"runtimeConfig.json"}
