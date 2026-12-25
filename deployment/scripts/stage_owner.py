#!/usr/bin/env python3
"""Check or release the owner lock on a stage's us-east-1 stacks (spec 2026-12-15-us-east-1-stage-owner).

``cms-<stage>-ui-waf``, ``cms-<stage>-ui-analytics`` and ``cms-<stage>-ota-detection-global`` are owned by one Region
per stage. Each carries an IAM managed policy ``<stack>-owner-lock`` whose path names the owner
(``/cms-stage-owner/<owner>/``) and termination protection.

  check    Read-only. Exit 0 if this deploy agrees with the locks (or the stacks / locks don't exist yet), exit 2 with
           the reason if it doesn't. ``make deploy-all`` runs it before phase 1.
  release  Owner Region only. Turns termination protection off on the stacks that exist, so the owner's teardown
           can delete them. Needs ``--yes``. Refuses if a lock names another Region.
  role     No AWS call. Prints ``owner`` or ``consumer`` for this deploy; the Makefile skips or refuses the targets
           that deploy the three stacks in a consumer Region (app.py does not build them there).

Owner Region for this deploy: ``CMS_STAGE_OWNER_REGION``, else ``--region``. app.py reads context
``-c stageOwnerRegion`` before the env var; the Makefile sets both from the same ``config/<stage>.env`` line, so they
agree there. A hand-run ``cdk deploy -c stageOwnerRegion=X`` is not seen by this script.

    python3 scripts/stage_owner.py check --stage staging --region us-west-2
    python3 scripts/stage_owner.py release --stage staging --region us-west-2 --yes
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stacks import _stage_owner  # noqa: E402

STACK_REGION = "us-east-1"
STACK_SUFFIXES = ("ui-waf", "ui-analytics", "ota-detection-global")
EXIT_REFUSED = 2


def stage_stack_names(stage: str) -> list[str]:
    return [f"cms-{stage}-{suffix}" for suffix in STACK_SUFFIXES]


def lock_owner(cfn, stack_name: str) -> tuple[bool, str | None]:
    """``(stack_exists, owner)``; owner is None when the stack has no lock (deployed before the lock existed)."""
    try:
        resp = cfn.describe_stack_resource(StackName=stack_name, LogicalResourceId=_stage_owner.LOCK_ID)
    except cfn.exceptions.ClientError as exc:
        msg = str(exc)
        if "does not exist" in msg and f"Stack '{stack_name}'" in msg:
            return False, None
        if "does not exist" in msg:  # stack exists, resource doesn't
            return True, None
        raise
    arn = resp["StackResourceDetail"].get("PhysicalResourceId", "")
    # arn:aws:iam::<account>:policy/cms-stage-owner/<owner>/<name>
    marker = ":policy" + _stage_owner.LOCK_PATH_ROOT
    if marker not in arn:
        raise RuntimeError(f"{stack_name}: unexpected lock physical id {arn!r}")
    owner = arn.split(marker, 1)[1].split("/", 1)[0]
    return True, _stage_owner.validate_region(owner, f"{stack_name} lock owner")


def check(cfn, stage: str, region: str, owner: str, explicit: bool, out=print) -> int:
    """``explicit``: the owner came from CMS_STAGE_OWNER_REGION rather than the default. Claiming an existing stack
    that has no lock yet (deployed before the lock existed) needs an explicit owner, so a second Region cannot take
    over a stage it never declared."""
    role = "owner" if region == owner else "consumer"
    refused = 0
    for name in stage_stack_names(stage):
        exists, locked_by = lock_owner(cfn, name)
        if not exists:
            out(f"  {name}: not deployed")
        elif locked_by is None and not explicit:
            refused += 1
            out(f"  {name}: deployed without an owner lock. Set CMS_STAGE_OWNER_REGION to the Region that owns "
                "this stage (the one whose OTA API role the detection stack watches) before deploying.")
        elif locked_by is None:
            out(f"  {name}: no owner lock yet (the next deploy from the owner Region {owner} adds it)")
        elif locked_by != owner:
            refused += 1
            out(f"  {name}: owned by {locked_by}, but this deploy says the owner is {owner}. "
                f"Set CMS_STAGE_OWNER_REGION={locked_by} to deploy {region} as a consumer, or move the "
                "ownership deliberately (docs/DEPLOYMENT.md § Stage owner Region).")
        else:
            out(f"  {name}: owned by {locked_by} (ok)")
    out(f"stage {stage}: deploying {region} as the {role} (owner {owner})"
        + (": REFUSED" if refused else ""))
    return EXIT_REFUSED if refused else 0


def release(cfn, stage: str, region: str, owner: str, out=print) -> int:
    if region != owner:
        out(f"release: {region} is not the owner of stage {stage} ({owner}); only the owner tears these down")
        return EXIT_REFUSED
    targets = []
    for name in stage_stack_names(stage):
        exists, locked_by = lock_owner(cfn, name)
        if not exists:
            continue
        if locked_by not in (None, region):
            out(f"release: {name} is owned by {locked_by}, not {region}; nothing changed")
            return EXIT_REFUSED
        targets.append(name)
    for name in targets:
        cfn.update_termination_protection(EnableTerminationProtection=False, StackName=name)
        out(f"  {name}: termination protection off")
    out(f"release: {len(targets)} stack(s) ready for the owner's teardown")
    return 0


def main(argv: list[str] | None = None, session_factory=None, out=print) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=["check", "release", "role"])
    parser.add_argument("--stage", required=True)
    parser.add_argument("--region", required=True, help="the Region this deploy or teardown runs in")
    parser.add_argument("--profile")
    parser.add_argument("--yes", action="store_true", help="required for release")
    args = parser.parse_args(argv)

    region = _stage_owner.validate_region(args.region)
    owner = _stage_owner.resolve_owner_region(region, None, env=os.environ)
    explicit = bool(os.environ.get(_stage_owner.ENV_VAR))
    if args.command == "role":
        out("owner" if region == owner else "consumer")
        return 0
    if args.command == "release" and not args.yes:
        print("release turns termination protection off; pass --yes", file=sys.stderr)
        return EXIT_REFUSED

    if session_factory is None:
        import boto3  # noqa: PLC0415

        session_factory = boto3.Session
    session = session_factory(profile_name=args.profile) if args.profile else session_factory()
    cfn = session.client("cloudformation", region_name=STACK_REGION)
    if args.command == "check":
        return check(cfn, args.stage, region, owner, explicit, out=out)
    return release(cfn, args.stage, region, owner, out=out)


if __name__ == "__main__":
    sys.exit(main())
