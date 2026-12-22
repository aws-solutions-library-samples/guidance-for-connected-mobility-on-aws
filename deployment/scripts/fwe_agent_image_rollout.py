#!/usr/bin/env python3
"""FWE agent image rollout helpers — dry run by default.

Subcommands
-----------
register --from <family:rev> --image <repo@sha256:64hex> [--container <name>] [--apply]
    Register a new ECS task-definition revision that is identical to the source
    revision except for one container's image.  Refuses (exit 2) unless:

    * ``--image`` contains ``@sha256:`` followed by exactly 64 hex characters.
    * ``--from`` is the family's latest ACTIVE revision
      (``list_task_definitions familyPrefix=<family> status=ACTIVE sort=DESC``).

    After registering, re-describes the new revision (include=['TAGS']) and
    refuses (exit 1) unless the diff of the stripped source vs the new revision
    equals exactly one path (``containerDefinitions[name=<container>].image``),
    that path's new value equals ``--image``, and the tags are preserved.

    Registering a revision in the family makes it live for every new agent
    start at once: ECS ``RunTask`` on a family always uses the latest ACTIVE
    revision.  Rollback is deregistering the new revision.

    On any post-register failure, prints the new ARN and the exact
    ``aws ecs deregister-task-definition`` command to stderr before exiting 1.

Output names only — never prints environment variable values or container
``environment`` / ``secrets`` values.
"""
from __future__ import annotations

import argparse
import copy
import os
import re
import sys
from typing import Any

import boto3


_STRIP_FIELDS = frozenset({
    "taskDefinitionArn",
    "revision",
    "status",
    "requiresAttributes",
    "compatibilities",
    "registeredAt",
    "registeredBy",
    "deregisteredAt",
})

# --image must carry a content-addressable digest.
_IMAGE_DIGEST_RE = re.compile(r"[A-Za-z0-9._/:-]+@sha256:[0-9a-f]{64}")


def deep_diff(
    a: Any,
    b: Any,
    path: str = "",
) -> list[tuple[str, Any, Any]]:
    """Return every leaf difference as ``(path, old_value, new_value)``.

    Lists whose elements are ALL dicts with a unique ``name`` key are matched
    by that key so that reordering does not look like a content change.  If any
    element lacks ``name`` or names are duplicated, the list falls back to
    positional comparison (fail closed: a length mismatch is reported as a
    single diff on the list itself).
    """
    diffs: list[tuple[str, Any, Any]] = []

    if type(a) is not type(b):
        diffs.append((path, a, b))
        return diffs

    if isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            child = f"{path}.{k}" if path else k
            if k not in a:
                diffs.append((child, None, b[k]))
            elif k not in b:
                diffs.append((child, a[k], None))
            else:
                diffs.extend(deep_diff(a[k], b[k], child))

    elif isinstance(a, list):
        # Use name-keyed matching only when every item in BOTH lists is a dict
        # with a unique "name" key.  Mixed items or duplicates fall back to
        # positional comparison (fail closed).
        def _all_uniquely_named(lst: list) -> bool:
            if not lst:
                return False
            names = []
            for item in lst:
                if not (isinstance(item, dict) and "name" in item):
                    return False
                names.append(item["name"])
            return len(names) == len(set(names))

        if _all_uniquely_named(a) and _all_uniquely_named(b):
            a_by_name = {item["name"]: item for item in a}
            b_by_name = {item["name"]: item for item in b}
            for name in sorted(set(a_by_name) | set(b_by_name)):
                child = f"{path}[name={name}]"
                if name not in a_by_name:
                    diffs.append((child, None, b_by_name[name]))
                elif name not in b_by_name:
                    diffs.append((child, a_by_name[name], None))
                else:
                    diffs.extend(deep_diff(a_by_name[name], b_by_name[name], child))
        else:
            if len(a) != len(b):
                diffs.append((path, a, b))
            else:
                for i, (ai, bi) in enumerate(zip(a, b)):
                    diffs.extend(deep_diff(ai, bi, f"{path}[{i}]"))

    else:
        if a != b:
            diffs.append((path, a, b))

    return diffs


def _strip_readonly(td: dict) -> dict:
    """Strip ECS-managed read-only fields before calling register_task_definition."""
    return {k: v for k, v in td.items() if k not in _STRIP_FIELDS}


def _extract_family(from_rev: str) -> str:
    """Return the bare family name from an ARN or family:revision reference."""
    if from_rev.startswith("arn:"):
        # arn:aws:ecs:<region>:<account>:task-definition/<family>:<rev>
        return from_rev.split("task-definition/")[-1].rsplit(":", 1)[0]
    # family:revision short form
    return from_rev.rsplit(":", 1)[0]


def _parse_revision(ref: str) -> int:
    """Extract the integer revision number from an ARN or family:revision reference."""
    return int(ref.rsplit(":", 1)[-1])


def _region(args: argparse.Namespace) -> str:
    """--region, else $AWS_REGION; no silent default (a wrong region reads the wrong state)."""
    region = args.region or os.environ.get("AWS_REGION")
    if not region:
        print("error: pass --region or set AWS_REGION", file=sys.stderr)
        sys.exit(2)
    return region


def cmd_register(args: argparse.Namespace, ecs_client: Any = None) -> None:
    """register subcommand: image-only task-definition revision."""
    region = _region(args)
    if ecs_client is None:
        ecs_client = boto3.client("ecs", region_name=region)

    # Validate --image must carry a content-addressable digest.
    if not _IMAGE_DIGEST_RE.fullmatch(args.image):
        print(
            "error: --image must contain @sha256:<64-hex-chars> (got a tag-form or bare ref)",
            file=sys.stderr,
        )
        sys.exit(2)

    # Verify --from is the family's latest ACTIVE revision.
    family = _extract_family(args.from_rev)
    list_resp = ecs_client.list_task_definitions(
        familyPrefix=family,
        status="ACTIVE",
        sort="DESC",
    )
    latest_arns = list_resp.get("taskDefinitionArns", [])
    if not latest_arns:
        print(
            f"error: no ACTIVE task definitions found for family {family!r}",
            file=sys.stderr,
        )
        sys.exit(2)

    from_rev_num = _parse_revision(args.from_rev)
    latest_rev_num = _parse_revision(latest_arns[0])
    if from_rev_num != latest_rev_num:
        print(
            "error: --from is not the latest ACTIVE revision",
            file=sys.stderr,
        )
        print(f"  --from:  {args.from_rev}", file=sys.stderr)
        print(f"  latest:  {latest_arns[0]}", file=sys.stderr)
        sys.exit(2)

    # Read the source revision (with tags).
    resp = ecs_client.describe_task_definition(
        taskDefinition=args.from_rev,
        include=["TAGS"],
    )
    source_tags = resp.get("tags", [])
    source = _strip_readonly(resp["taskDefinition"])

    # Build the candidate — identical to source except the target container's image.
    container_name = args.container
    candidate = copy.deepcopy(source)
    for container in candidate["containerDefinitions"]:
        if container["name"] == container_name:
            container["image"] = args.image
            break
    else:
        print(
            f"error: container {container_name!r} not found in task definition",
            file=sys.stderr,
        )
        sys.exit(2)

    # The deep diff of source vs candidate must equal exactly one path.
    diffs = deep_diff(source, candidate)
    expected_path = f"containerDefinitions[name={container_name}].image"

    if len(diffs) != 1 or diffs[0][0] != expected_path:
        print(
            f"error: diff is not image-only ({len(diffs)} path(s) differ)",
            file=sys.stderr,
        )
        for diff_path, _old, _new in diffs:
            print(f"  {diff_path}", file=sys.stderr)
        sys.exit(2)

    path, old_image, new_image = diffs[0]
    print(f"diff: {path}")
    print(f"  old: {old_image}")
    print(f"  new: {new_image}")

    if not args.apply:
        print("dry run: pass --apply to register")
        return

    # Register the new revision.
    register_kwargs: dict[str, Any] = dict(candidate)
    if source_tags:
        register_kwargs["tags"] = source_tags
    new_resp = ecs_client.register_task_definition(**register_kwargs)
    new_arn = new_resp["taskDefinition"]["taskDefinitionArn"]
    # The revision is live for every new agent start from this moment (agent starts run the
    # family's latest ACTIVE revision), so say so before anything else can fail.
    print(f"registered (verifying): {new_arn}")
    print(
        f"rollback: aws ecs deregister-task-definition --task-definition {new_arn} --region {region}"
    )

    # Re-describe and re-verify (ECS may add or normalise fields; ensure only
    # the target container's image changed, tags are preserved, and the new
    # value equals --image).
    re_resp = ecs_client.describe_task_definition(
        taskDefinition=new_arn,
        include=["TAGS"],
    )
    re_td = _strip_readonly(re_resp["taskDefinition"])
    re_tags = re_resp.get("tags", [])

    def _fail_post_register(msg: str, details: list[str] | None = None) -> None:
        """Print failure, the new ARN, and the rollback command, then exit 1."""
        print(f"error: {msg}", file=sys.stderr)
        if details:
            for line in details:
                print(f"  {line}", file=sys.stderr)
        print(f"new revision: {new_arn}", file=sys.stderr)
        print(
            f"rollback: aws ecs deregister-task-definition"
            f" --task-definition {new_arn} --region {region}",
            file=sys.stderr,
        )
        sys.exit(1)

    # Compare tags (order-independent).
    source_tags_set = {(t["key"], t["value"]) for t in source_tags}
    re_tags_set = {(t["key"], t["value"]) for t in re_tags}
    if source_tags_set != re_tags_set:
        _fail_post_register(
            f"post-register tags differ "
            f"(source {len(source_tags)}, new {len(re_tags)})"
        )

    # Compare task-definition content.
    re_diffs = deep_diff(source, re_td)
    if len(re_diffs) != 1 or re_diffs[0][0] != expected_path:
        _fail_post_register(
            f"post-register diff is not image-only ({len(re_diffs)} path(s))",
            [d[0] for d in re_diffs],
        )

    # Assert the registered image equals --image.
    new_value = re_diffs[0][2]
    if new_value != args.image:
        _fail_post_register(
            "post-register image does not equal --image",
            [f"expected: {args.image}", f"got:      {new_value}"],
        )

    print(f"registered: {new_arn}")


def _make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fwe_agent_image_rollout",
        description="FWE agent image rollout helpers (dry run by default).",
    )
    parser.add_argument(
        "--region",
        default=None,
        metavar="REGION",
        help="AWS region (default: $AWS_REGION; required if unset).",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    # --- register subcommand ---
    reg = sub.add_parser(
        "register",
        help="Register an image-only task-definition revision.",
    )
    reg.add_argument(
        "--from",
        dest="from_rev",
        required=True,
        metavar="FAMILY:REV",
        help=(
            "Source task definition (family:revision or ARN); "
            "must be the family's latest ACTIVE revision."
        ),
    )
    reg.add_argument(
        "--container",
        default="fwe-agent",
        help="Container name whose image is updated (default: fwe-agent).",
    )
    reg.add_argument(
        "--image",
        required=True,
        help="New image reference — must include @sha256:<64-hex-chars> digest.",
    )
    reg.add_argument(
        "--apply",
        action="store_true",
        help="Register the new revision (default: dry run).",
    )

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = _make_parser()
    args = parser.parse_args(argv)
    if args.command == "register":
        cmd_register(args)


if __name__ == "__main__":
    main()
