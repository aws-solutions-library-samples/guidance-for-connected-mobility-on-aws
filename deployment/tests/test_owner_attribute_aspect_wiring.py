# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""app.py applies the shared ``OwnerAttributeGrantAspect`` to the whole app, exempting only the storage stack's
coverage job role by its exact construct path (spec 2026-12-17-platform-core-modules D12, G3 T4).

The aspect's behaviour is tested in the shared repo (``python/tests/test_owner_attribute_aspect.py``). Here: the
wiring, and that the coverage role (the one core role whose Scan names owner fields) synthesizes under the aspect
while a hand-written owner statement on another storage role fails.
"""
import ast
import sys
from pathlib import Path

import pytest

DEPLOYMENT = Path(__file__).resolve().parents[1]
REPO = DEPLOYMENT.parent
sys.path.insert(0, str(DEPLOYMENT))
sys.path.insert(0, str(REPO / "shared" / "python"))


def _app_calls():
    tree = ast.parse((DEPLOYMENT / "app.py").read_text())
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call)]


def test_app_adds_the_aspect_to_the_app_with_only_the_storage_core_paths():
    adds = []
    for call in _app_calls():
        func = call.func
        if not (isinstance(func, ast.Attribute) and func.attr == "add" and call.args):
            continue
        target = func.value
        if not (isinstance(target, ast.Call) and isinstance(target.func, ast.Attribute)
                and target.func.attr == "of" and isinstance(target.func.value, ast.Name)
                and target.func.value.id == "Aspects" and len(target.args) == 1
                and isinstance(target.args[0], ast.Name) and target.args[0].id == "app"):
            continue
        aspect = call.args[0]
        if isinstance(aspect, ast.Call) and getattr(aspect.func, "id", None) == "OwnerAttributeGrantAspect":
            adds.append(aspect)
    assert len(adds) == 1, "app.py must add OwnerAttributeGrantAspect to Aspects.of(app) exactly once"
    keywords = {k.arg: ast.unparse(k.value) for k in adds[0].keywords}
    assert keywords == {"core_role_paths": "storage_stack.owner_attribute_core_role_paths"}, keywords


@pytest.fixture(scope="module")
def storage():
    from aws_cdk import App, Environment

    from stacks.storage_stack import StorageStack

    app = App()
    stack = StorageStack(app, "cms-test-storage", env=Environment(account="123456789012", region="us-west-2"))
    return app, stack


def test_the_core_path_is_the_coverage_role_only(storage):
    _, stack = storage
    assert stack.owner_attribute_core_role_paths == [stack.vehicle_attribute_coverage_fn.role.node.path]


def test_storage_synthesizes_under_the_aspect_and_refuses_another_owner_statement():
    from aws_cdk import App, Aspects, Environment
    from aws_cdk import aws_iam as iam
    from cms_platform import load_contract
    from cms_platform.aspects import OwnerAttributeGrantAspect

    from stacks.storage_stack import StorageStack

    app = App()
    stack = StorageStack(app, "cms-test-storage", env=Environment(account="123456789012", region="us-west-2"))
    Aspects.of(app).add(OwnerAttributeGrantAspect(load_contract(),
                                                  core_role_paths=stack.owner_attribute_core_role_paths))
    app.synth()  # the coverage role passes

    app2 = App()
    stack2 = StorageStack(app2, "cms-test-storage", env=Environment(account="123456789012", region="us-west-2"))
    rogue = iam.Role(stack2, "Rogue", assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"))
    rogue.add_to_policy(iam.PolicyStatement(actions=["dynamodb:GetItem"], resources=["*"], conditions={
        "ForAllValues:StringEquals": {"dynamodb:Attributes": ["vin", "inServiceDate"]}}))
    Aspects.of(app2).add(OwnerAttributeGrantAspect(load_contract(),
                                                   core_role_paths=stack2.owner_attribute_core_role_paths))
    with pytest.raises(Exception, match="not built for a reader"):
        app2.synth()
