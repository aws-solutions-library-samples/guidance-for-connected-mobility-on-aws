"""Tests for fwe_agent_image_rollout.py.

Coverage
--------
register subcommand:
  - dry run: prints diff, does not call register_task_definition
  - apply: registers, prints ARN; test fails when deep_diff checks only
    container names instead of full content (guard on name-only diff check)
  - copies source tags to register_task_definition and verifies on re-describe
  - refuses (exit 2) when --image has no @sha256:<64-hex-chars> digest; test
    fails when a tag-form image is accepted
  - refuses (exit 2) when --from is not the latest ACTIVE revision; no
    describe or register call is made; test fails when the check is skipped
  - refuses (exit 2) when diff has 0 paths (source image == new image)
  - refuses (exit 2) when container name is absent from task definition
  - refuses (exit 1) when re-describe after registration shows extra changes;
    prints new ARN and deregister command to stderr
  - refuses (exit 1) when post-register image value != --image; prints ARN
    and deregister command; test fails when the value assertion is skipped
  - refuses (exit 1) when post-register tags differ from source tags; test
    fails when the tags comparison is skipped
  - refuses (exit 1) when another container's image changed post-register
  - refuses (exit 1) when environment changes in another container post-register

deep_diff unit tests:
  - name-keyed list items are matched by name, not position
  - full content of each named item is compared (not just the name key);
    test fails when only container names are checked
  - duplicate names → fall back to positional comparison
  - mixed items (some without "name") → fall back to positional comparison
  - different lengths with fallback → single diff on the list itself

No real AWS calls are made.  All service interactions use botocore.stub.Stubber.
"""
from __future__ import annotations

import argparse
import sys

import boto3
import pytest
from botocore.stub import Stubber

import fwe_agent_image_rollout as rollout

# ---------------------------------------------------------------------------
# Shared constants
# ---------------------------------------------------------------------------

ACCOUNT = "111111111111"
REGION = "us-east-1"
FAMILY = "cms-staging-fwe-agent"

OLD_IMAGE = "public.ecr.aws/example/cms-fwe-agent:v0.5.0"
# NEW_IMAGE must carry a content-addressable digest.
NEW_IMAGE = (
    f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com"
    f"/cdk-ecs-assets@sha256:{'a' * 64}"
)
# TAG_IMAGE has no digest — used to verify the digest-validation refusal.
TAG_IMAGE = (
    f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com"
    "/cdk-ecs-assets:cms-fwe-agent-fwe135"
)

OLD_ARN = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{FAMILY}:65"
NEW_ARN = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{FAMILY}:66"


# ---------------------------------------------------------------------------
# Stub-response builders
# ---------------------------------------------------------------------------

def _td(
    *,
    image: str = OLD_IMAGE,
    arn: str = OLD_ARN,
    revision: int = 65,
    extra_containers: list[dict] | None = None,
    extra_field: dict | None = None,
) -> dict:
    """Minimal but schema-valid ECS task definition dict."""
    containers: list[dict] = [{"name": "fwe-agent", "image": image, "cpu": 0}]
    if extra_containers:
        containers.extend(extra_containers)
    td: dict = {
        "taskDefinitionArn": arn,
        "family": FAMILY,
        "revision": revision,
        "status": "ACTIVE",
        "requiresAttributes": [],
        "compatibilities": ["FARGATE"],
        "registeredAt": "2024-11-10T00:00:00Z",
        "registeredBy": f"arn:aws:iam::{ACCOUNT}:role/deployer",
        "containerDefinitions": containers,
        "requiresCompatibilities": ["FARGATE"],
        "cpu": "256",
        "memory": "512",
    }
    if extra_field:
        td.update(extra_field)
    return td


def _describe_resp(
    *,
    image: str = OLD_IMAGE,
    arn: str = OLD_ARN,
    revision: int = 65,
    tags: list[dict] | None = None,
    extra_containers: list[dict] | None = None,
) -> dict:
    return {
        "taskDefinition": _td(
            image=image, arn=arn, revision=revision,
            extra_containers=extra_containers,
        ),
        "tags": tags or [],
    }


def _register_resp(
    *,
    image: str = NEW_IMAGE,
    arn: str = NEW_ARN,
    extra_containers: list[dict] | None = None,
) -> dict:
    return {
        "taskDefinition": _td(image=image, arn=arn, revision=66,
                               extra_containers=extra_containers),
        "tags": [],
    }


def _list_td_resp(arns: list[str] | None = None) -> dict:
    """list_task_definitions stub — latest ACTIVE revision(s)."""
    # Newest first, with an older ACTIVE revision behind it, as ECS returns with sort=DESC:
    # reading the wrong end of the list must fail a test.
    older = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{FAMILY}:63"
    return {"taskDefinitionArns": arns if arns is not None else [OLD_ARN, older]}


# The guard's QUERY is pinned, not only its decision: ASC order, a dropped sort or a missing
# include=["TAGS"] would pass every decision test (review cycle 2).
LIST_PARAMS = {"familyPrefix": FAMILY, "status": "ACTIVE", "sort": "DESC"}
SRC_DESCRIBE_PARAMS = {"taskDefinition": f"{FAMILY}:65", "include": ["TAGS"]}


# ---------------------------------------------------------------------------
# Argument-namespace builder
# ---------------------------------------------------------------------------

def _reg_args(
    *,
    from_rev: str = f"{FAMILY}:65",
    container: str = "fwe-agent",
    image: str = NEW_IMAGE,
    apply: bool = False,
    region: str = REGION,
) -> argparse.Namespace:
    return argparse.Namespace(
        from_rev=from_rev,
        container=container,
        image=image,
        apply=apply,
        region=region,
    )


# ---------------------------------------------------------------------------
# register — success paths
# ---------------------------------------------------------------------------

def test_register_dry_run(capsys):
    """Dry run: list and describe are called, diff is printed, register is NOT called."""
    ecs = boto3.client("ecs", region_name=REGION)
    with Stubber(ecs) as stubber:
        stubber.add_response("list_task_definitions", _list_td_resp(), expected_params=LIST_PARAMS)
        stubber.add_response("describe_task_definition", _describe_resp(), expected_params=SRC_DESCRIBE_PARAMS)
        rollout.cmd_register(_reg_args(), ecs)
        stubber.assert_no_pending_responses()

    out, _ = capsys.readouterr()
    assert "containerDefinitions[name=fwe-agent].image" in out
    assert OLD_IMAGE in out
    assert NEW_IMAGE in out
    assert "dry run" in out


def test_register_apply(capsys):
    """Apply mode: registers the new revision and prints the new ARN.

    When deep_diff checks only container names (not their full content),
    the diff returns 0 paths instead of 1, causing exit 2 — this test
    fails (expected no exception, got SystemExit).
    """
    ecs = boto3.client("ecs", region_name=REGION)
    with Stubber(ecs) as stubber:
        stubber.add_response("list_task_definitions", _list_td_resp(), expected_params=LIST_PARAMS)
        stubber.add_response("describe_task_definition", _describe_resp(), expected_params=SRC_DESCRIBE_PARAMS)
        stubber.add_response("register_task_definition", _register_resp())
        stubber.add_response("describe_task_definition",
                             _describe_resp(image=NEW_IMAGE, arn=NEW_ARN, revision=66))
        rollout.cmd_register(_reg_args(apply=True), ecs)
        stubber.assert_no_pending_responses()

    out, _ = capsys.readouterr()
    assert NEW_ARN in out
    assert "registered:" in out


def test_register_apply_copies_source_tags(capsys):
    """Tags from the source revision are forwarded to register_task_definition
    and must still match on re-describe."""
    source_tags = [{"key": "Project", "value": "cms"}]
    ecs = boto3.client("ecs", region_name=REGION)
    with Stubber(ecs) as stubber:
        stubber.add_response("list_task_definitions", _list_td_resp(), expected_params=LIST_PARAMS)
        stubber.add_response("describe_task_definition",
                             _describe_resp(tags=source_tags), expected_params=SRC_DESCRIBE_PARAMS)
        stubber.add_response("register_task_definition",
                             _register_resp(),
                             expected_params={
                                 "family": FAMILY,
                                 "containerDefinitions": [
                                     {"name": "fwe-agent", "image": NEW_IMAGE, "cpu": 0}
                                 ],
                                 "requiresCompatibilities": ["FARGATE"],
                                 "cpu": "256",
                                 "memory": "512",
                                 "tags": source_tags,
                             })
        # Re-describe returns the same tags (required for post-register check).
        stubber.add_response("describe_task_definition",
                             _describe_resp(image=NEW_IMAGE, arn=NEW_ARN,
                                            revision=66, tags=source_tags))
        rollout.cmd_register(_reg_args(apply=True), ecs)
        stubber.assert_no_pending_responses()


# ---------------------------------------------------------------------------
# register — refusal paths
# ---------------------------------------------------------------------------

def test_register_refuses_image_no_digest():
    """Exit 2 when --image does not contain @sha256:<64-hex-chars> digest.

    Test fails when a tag-form image is accepted (digest validation skipped).
    """
    ecs = boto3.client("ecs", region_name=REGION)
    with Stubber(ecs) as stubber:
        # No API calls expected — validation fires before any service call.
        with pytest.raises(SystemExit) as exc:
            rollout.cmd_register(_reg_args(image=TAG_IMAGE), ecs)
        stubber.assert_no_pending_responses()
    assert exc.value.code == 2


@pytest.mark.parametrize("image", [
    NEW_IMAGE + "0",                       # 65 hex characters
    NEW_IMAGE + "junk",                    # trailing characters after the digest
    NEW_IMAGE.split("@")[1],               # no repository before the digest
    NEW_IMAGE.split("@sha256:")[0] + "@sha256:" + NEW_IMAGE.split("@sha256:")[1].upper(),  # upper-case hex
])
def test_register_refuses_malformed_digest(image):
    """The digest must be the whole tail: <repo>@sha256:<exactly 64 lower-case hex>."""
    ecs = boto3.client("ecs", region_name=REGION)
    with Stubber(ecs) as stubber:
        with pytest.raises(SystemExit) as exc:
            rollout.cmd_register(_reg_args(image=image), ecs)
        stubber.assert_no_pending_responses()
    assert exc.value.code == 2


def test_register_refuses_from_not_latest(capsys):
    """Exit 2 when --from is not the latest ACTIVE revision; no describe or
    register call is made.

    Test fails when the latest-revision check is skipped.
    """
    ecs = boto3.client("ecs", region_name=REGION)
    with Stubber(ecs) as stubber:
        # Latest is :66 but --from is :65.
        stubber.add_response("list_task_definitions",
                             {"taskDefinitionArns": [NEW_ARN]}, expected_params=LIST_PARAMS)
        # describe_task_definition and register_task_definition must NOT be called.
        with pytest.raises(SystemExit) as exc:
            rollout.cmd_register(_reg_args(), ecs)
        stubber.assert_no_pending_responses()
    assert exc.value.code == 2
    _, err = capsys.readouterr()
    assert NEW_ARN in err  # latest ARN is printed to stderr


def test_register_refuses_no_diff():
    """Exit 2 when source image already equals the requested new image (0 diffs)."""
    ecs = boto3.client("ecs", region_name=REGION)
    with Stubber(ecs) as stubber:
        stubber.add_response("list_task_definitions", _list_td_resp(), expected_params=LIST_PARAMS)
        # Source image already equals the requested image.
        stubber.add_response("describe_task_definition",
                             _describe_resp(image=NEW_IMAGE), expected_params=SRC_DESCRIBE_PARAMS)
        with pytest.raises(SystemExit) as exc:
            rollout.cmd_register(_reg_args(image=NEW_IMAGE), ecs)
    assert exc.value.code == 2


def test_register_refuses_container_not_found():
    """Exit 2 when the named container is not in the task definition."""
    ecs = boto3.client("ecs", region_name=REGION)
    with Stubber(ecs) as stubber:
        stubber.add_response("list_task_definitions", _list_td_resp(), expected_params=LIST_PARAMS)
        stubber.add_response("describe_task_definition", _describe_resp(), expected_params=SRC_DESCRIBE_PARAMS)
        with pytest.raises(SystemExit) as exc:
            rollout.cmd_register(_reg_args(container="no-such-container"), ecs)
    assert exc.value.code == 2


def test_register_refuses_post_register_extra_diff(capsys):
    """Exit 1 when re-describe shows an unexpected extra change; ARN and
    deregister command are printed to stderr."""
    ecs = boto3.client("ecs", region_name=REGION)
    with Stubber(ecs) as stubber:
        stubber.add_response("list_task_definitions", _list_td_resp(), expected_params=LIST_PARAMS)
        stubber.add_response("describe_task_definition", _describe_resp(), expected_params=SRC_DESCRIBE_PARAMS)
        stubber.add_response("register_task_definition", _register_resp())
        # Re-describe returns the new image AND an unexpected cpu change.
        changed_td = _td(image=NEW_IMAGE, arn=NEW_ARN, revision=66)
        changed_td["containerDefinitions"][0]["cpu"] = 512  # unexpected
        stubber.add_response("describe_task_definition",
                             {"taskDefinition": changed_td, "tags": []})
        with pytest.raises(SystemExit) as exc:
            rollout.cmd_register(_reg_args(apply=True), ecs)
    assert exc.value.code == 1
    _, err = capsys.readouterr()
    assert NEW_ARN in err
    assert "deregister-task-definition" in err


def test_register_refuses_post_register_new_value_not_image(capsys):
    """Exit 1 when post-register image value != --image; prints ARN and
    deregister command to stderr.

    Test fails when the image-value assertion is skipped.
    """
    wrong_image = (
        f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com"
        f"/cdk-ecs-assets@sha256:{'b' * 64}"
    )
    ecs = boto3.client("ecs", region_name=REGION)
    with Stubber(ecs) as stubber:
        stubber.add_response("list_task_definitions", _list_td_resp(), expected_params=LIST_PARAMS)
        stubber.add_response("describe_task_definition", _describe_resp(), expected_params=SRC_DESCRIBE_PARAMS)
        stubber.add_response("register_task_definition",
                             _register_resp(image=wrong_image))
        # Re-describe: fwe-agent image is wrong_image, not NEW_IMAGE.
        stubber.add_response("describe_task_definition",
                             _describe_resp(image=wrong_image, arn=NEW_ARN, revision=66))
        with pytest.raises(SystemExit) as exc:
            rollout.cmd_register(_reg_args(apply=True), ecs)
    assert exc.value.code == 1
    _, err = capsys.readouterr()
    assert NEW_ARN in err
    assert "deregister-task-definition" in err


def test_register_refuses_post_register_tags_differ(capsys):
    """Exit 1 when post-register tags differ from source tags; prints ARN and
    deregister command to stderr.

    Test fails when the tags comparison is skipped.
    """
    source_tags = [{"key": "Project", "value": "cms"}]
    ecs = boto3.client("ecs", region_name=REGION)
    with Stubber(ecs) as stubber:
        stubber.add_response("list_task_definitions", _list_td_resp(), expected_params=LIST_PARAMS)
        stubber.add_response("describe_task_definition",
                             _describe_resp(tags=source_tags), expected_params=SRC_DESCRIBE_PARAMS)
        stubber.add_response("register_task_definition", _register_resp())
        # Re-describe returns different tags.
        stubber.add_response("describe_task_definition",
                             {"taskDefinition": _td(image=NEW_IMAGE, arn=NEW_ARN,
                                                     revision=66),
                              "tags": [{"key": "Project", "value": "other"}]})
        with pytest.raises(SystemExit) as exc:
            rollout.cmd_register(_reg_args(apply=True), ecs)
    assert exc.value.code == 1
    _, err = capsys.readouterr()
    assert NEW_ARN in err
    assert "deregister-task-definition" in err


def test_register_refuses_post_register_other_container_image_changed(capsys):
    """Exit 1 when re-describe shows another container's image changed."""
    sidecar = {"name": "sidecar", "image": "sidecar:v1", "cpu": 0}
    sidecar_changed = {"name": "sidecar", "image": "sidecar:v2", "cpu": 0}
    ecs = boto3.client("ecs", region_name=REGION)
    with Stubber(ecs) as stubber:
        stubber.add_response("list_task_definitions", _list_td_resp(), expected_params=LIST_PARAMS)
        stubber.add_response("describe_task_definition",
                             _describe_resp(extra_containers=[sidecar]), expected_params=SRC_DESCRIBE_PARAMS)
        stubber.add_response("register_task_definition",
                             _register_resp(extra_containers=[sidecar]))
        re_td = _td(image=NEW_IMAGE, arn=NEW_ARN, revision=66,
                    extra_containers=[sidecar_changed])
        stubber.add_response("describe_task_definition",
                             {"taskDefinition": re_td, "tags": []})
        with pytest.raises(SystemExit) as exc:
            rollout.cmd_register(_reg_args(apply=True), ecs)
    assert exc.value.code == 1
    _, err = capsys.readouterr()
    assert NEW_ARN in err
    assert "deregister-task-definition" in err


def test_register_refuses_post_register_env_change_other_container(capsys):
    """Exit 1 when re-describe shows environment change in a non-target container."""
    sidecar_before = {
        "name": "sidecar",
        "image": "sidecar:v1",
        "cpu": 0,
        "environment": [{"name": "MODE", "value": "prod"}],
    }
    sidecar_after = {
        "name": "sidecar",
        "image": "sidecar:v1",
        "cpu": 0,
        "environment": [{"name": "MODE", "value": "dev"}],
    }
    ecs = boto3.client("ecs", region_name=REGION)
    with Stubber(ecs) as stubber:
        stubber.add_response("list_task_definitions", _list_td_resp(), expected_params=LIST_PARAMS)
        stubber.add_response("describe_task_definition",
                             _describe_resp(extra_containers=[sidecar_before]), expected_params=SRC_DESCRIBE_PARAMS)
        stubber.add_response("register_task_definition",
                             _register_resp(extra_containers=[sidecar_before]))
        re_td = _td(image=NEW_IMAGE, arn=NEW_ARN, revision=66,
                    extra_containers=[sidecar_after])
        stubber.add_response("describe_task_definition",
                             {"taskDefinition": re_td, "tags": []})
        with pytest.raises(SystemExit) as exc:
            rollout.cmd_register(_reg_args(apply=True), ecs)
    assert exc.value.code == 1
    _, err = capsys.readouterr()
    assert NEW_ARN in err
    assert "deregister-task-definition" in err


# ---------------------------------------------------------------------------
# deep_diff — unit tests
# ---------------------------------------------------------------------------

def test_deep_diff_name_keyed_reorder_no_diff():
    """Reordering items in a name-keyed list is not a diff."""
    a = [{"name": "z", "val": 1}, {"name": "a", "val": 2}]
    b = [{"name": "a", "val": 2}, {"name": "z", "val": 1}]
    assert rollout.deep_diff(a, b) == []


def test_deep_diff_full_content_checked():
    """The full content of a named-list item is compared, not just the name.

    When deep_diff checks only container names, the diff returns [] here
    instead of one entry — a later ``len(diffs) != 1`` guard then produces
    exit 2 where none is expected, breaking the register success tests.
    """
    a = [{"name": "fwe-agent", "image": "old-ref"}]
    b = [{"name": "fwe-agent", "image": "new-ref"}]
    diffs = rollout.deep_diff(a, b)
    assert len(diffs) == 1
    path, old_val, new_val = diffs[0]
    assert path == "[name=fwe-agent].image"
    assert old_val == "old-ref"
    assert new_val == "new-ref"


def test_deep_diff_multiple_paths_reported():
    """Every changed leaf is reported, not just the first."""
    a = {"x": 1, "y": {"nested": 2}}
    b = {"x": 10, "y": {"nested": 20}}
    diffs = rollout.deep_diff(a, b)
    paths = [d[0] for d in diffs]
    assert "x" in paths
    assert "y.nested" in paths
    assert len(diffs) == 2


def test_deep_diff_absent_key():
    """A key present in one side but not the other is a diff."""
    diffs = rollout.deep_diff({"a": 1}, {"a": 1, "b": 2})
    assert len(diffs) == 1
    assert diffs[0] == ("b", None, 2)


def test_deep_diff_equal_structures():
    """Identical structures produce no diffs."""
    td = {
        "family": FAMILY,
        "containerDefinitions": [
            {"name": "fwe-agent", "image": OLD_IMAGE, "cpu": 0}
        ],
        "cpu": "256",
    }
    assert rollout.deep_diff(td, td) == []


def test_deep_diff_duplicate_names_fallback_positional():
    """Duplicate names → fall back to positional comparison.

    Two items share the name "x". The second items differ (v: 2 vs v: 3),
    which falls out as a positional diff at index 1.
    """
    a = [{"name": "x", "v": 1}, {"name": "x", "v": 2}]
    b = [{"name": "x", "v": 1}, {"name": "x", "v": 3}]
    diffs = rollout.deep_diff(a, b)
    assert len(diffs) == 1
    assert diffs[0][0] == "[1].v"


def test_deep_diff_mixed_name_items_fallback_positional():
    """List mixing dicts with and without 'name' → fall back to positional."""
    a = [{"name": "x", "v": 1}, {"no_name": True, "v": 2}]
    b = [{"name": "x", "v": 1}, {"no_name": True, "v": 3}]
    diffs = rollout.deep_diff(a, b)
    assert len(diffs) == 1
    assert diffs[0][0] == "[1].v"


def test_deep_diff_mixed_name_different_lengths():
    """Mixed-name list with different lengths → one diff on the list itself
    (fail closed)."""
    a = [{"name": "x"}, {"no_name": True}]
    b = [{"name": "x"}, {"no_name": True}, {"name": "z"}]
    diffs = rollout.deep_diff(a, b)
    assert len(diffs) == 1
    assert diffs[0][1] is a
    assert diffs[0][2] is b


# ---------------------------------------------------------------------------
# region — no silent default
# ---------------------------------------------------------------------------

def test_region_required_when_unset(monkeypatch):
    """No --region and no AWS_REGION: exit 2 before any client is built."""
    monkeypatch.delenv("AWS_REGION", raising=False)
    ecs = boto3.client("ecs", region_name=REGION)
    with Stubber(ecs) as stubber:
        with pytest.raises(SystemExit) as exc:
            rollout.cmd_register(_reg_args(region=None), ecs)
        stubber.assert_no_pending_responses()
    assert exc.value.code == 2


def test_register_prints_arn_and_rollback_before_verifying(capsys):
    """The new revision is live for every agent start once registered, so its ARN and the
    deregister command are printed before the re-describe, which can fail (throttling)."""
    ecs = boto3.client("ecs", region_name=REGION)
    with Stubber(ecs) as stubber:
        stubber.add_response("list_task_definitions", _list_td_resp(), expected_params=LIST_PARAMS)
        stubber.add_response("describe_task_definition", _describe_resp(),
                             expected_params=SRC_DESCRIBE_PARAMS)
        stubber.add_response("register_task_definition", _register_resp())
        stubber.add_client_error("describe_task_definition", service_error_code="ThrottlingException")
        with pytest.raises(Exception):
            rollout.cmd_register(_reg_args(apply=True), ecs)
    out, _ = capsys.readouterr()
    assert NEW_ARN in out
    assert f"deregister-task-definition --task-definition {NEW_ARN}" in out


# ---------------------------------------------------------------------------
# register --container vehicle-ecu (spec 2026-12-02-fwe-edge-interfaces, T9.1): the simulated
# OBD ECU ships in the vehicle-ecu sidecar image, rolled out the same way as the agent image.
# ---------------------------------------------------------------------------

ECU_OLD = "public.ecr.aws/example/cms-sim-service:v0.5.0"
ECU_NEW = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/cdk-ecs-assets@sha256:{'b' * 64}"


def _ecu(image: str) -> dict:
    return {"name": "vehicle-ecu", "image": image, "cpu": 0}


def test_register_vehicle_ecu_dry_run_names_only_that_container(capsys):
    ecs = boto3.client("ecs", region_name=REGION)
    with Stubber(ecs) as stubber:
        stubber.add_response("list_task_definitions", _list_td_resp(), expected_params=LIST_PARAMS)
        stubber.add_response("describe_task_definition", _describe_resp(extra_containers=[_ecu(ECU_OLD)]),
                             expected_params=SRC_DESCRIBE_PARAMS)
        rollout.cmd_register(_reg_args(container="vehicle-ecu", image=ECU_NEW), ecs)
        stubber.assert_no_pending_responses()
    out, _ = capsys.readouterr()
    assert "containerDefinitions[name=vehicle-ecu].image" in out
    assert "containerDefinitions[name=fwe-agent].image" not in out
    assert ECU_OLD in out and ECU_NEW in out


def test_register_vehicle_ecu_apply_leaves_the_agent_image(capsys):
    ecs = boto3.client("ecs", region_name=REGION)
    with Stubber(ecs) as stubber:
        stubber.add_response("list_task_definitions", _list_td_resp(), expected_params=LIST_PARAMS)
        stubber.add_response("describe_task_definition", _describe_resp(extra_containers=[_ecu(ECU_OLD)]),
                             expected_params=SRC_DESCRIBE_PARAMS)
        stubber.add_response("register_task_definition",
                             _register_resp(image=OLD_IMAGE, extra_containers=[_ecu(ECU_NEW)]),
                             expected_params={
                                 "family": FAMILY,
                                 "containerDefinitions": [
                                     {"name": "fwe-agent", "image": OLD_IMAGE, "cpu": 0},
                                     _ecu(ECU_NEW),
                                 ],
                                 "requiresCompatibilities": ["FARGATE"],
                                 "cpu": "256",
                                 "memory": "512",
                             })
        stubber.add_response("describe_task_definition",
                             {"taskDefinition": _td(image=OLD_IMAGE, arn=NEW_ARN, revision=66,
                                                    extra_containers=[_ecu(ECU_NEW)]), "tags": []})
        rollout.cmd_register(_reg_args(container="vehicle-ecu", image=ECU_NEW, apply=True), ecs)
        stubber.assert_no_pending_responses()
    out, _ = capsys.readouterr()
    assert NEW_ARN in out and "registered:" in out


def test_register_vehicle_ecu_refuses_when_the_agent_image_also_changed(capsys):
    ecs = boto3.client("ecs", region_name=REGION)
    with Stubber(ecs) as stubber:
        stubber.add_response("list_task_definitions", _list_td_resp(), expected_params=LIST_PARAMS)
        stubber.add_response("describe_task_definition", _describe_resp(extra_containers=[_ecu(ECU_OLD)]),
                             expected_params=SRC_DESCRIBE_PARAMS)
        stubber.add_response("register_task_definition",
                             _register_resp(image=OLD_IMAGE, extra_containers=[_ecu(ECU_NEW)]))
        stubber.add_response("describe_task_definition",
                             {"taskDefinition": _td(image=NEW_IMAGE, arn=NEW_ARN, revision=66,
                                                    extra_containers=[_ecu(ECU_NEW)]), "tags": []})
        with pytest.raises(SystemExit) as exc:
            rollout.cmd_register(_reg_args(container="vehicle-ecu", image=ECU_NEW, apply=True), ecs)
    assert exc.value.code == 1
    _, err = capsys.readouterr()
    assert NEW_ARN in err and "deregister-task-definition" in err


def test_register_vehicle_ecu_refuses_a_tag_image():
    ecs = boto3.client("ecs", region_name=REGION)
    with Stubber(ecs):
        with pytest.raises(SystemExit) as exc:
            rollout.cmd_register(_reg_args(container="vehicle-ecu", image=ECU_OLD), ecs)
    assert exc.value.code == 2
