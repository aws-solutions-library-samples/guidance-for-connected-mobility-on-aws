#!/usr/bin/env python3
"""Stage -> demo-secret names and Region, for any well-formed deployment stage.

WHY THIS EXISTS
---------------
Four operator scripts each carried their own two-entry table
(``staging`` -> us-west-2, ``prod`` -> us-east-1) and failed closed on any other
stage:

- ``assert_no_credential_in_assets.py`` (runs from ``make deploy-all`` phase 1)
- ``write_demo_passwords.py``
- ``deprivilege_demo_personas.py``
- ``rotate_demo_login.py``

``app.py`` defaults ``DEPLOYMENT_STAGE`` to ``dev``, so a customer who sets no
stage, or any name of their own, could not deploy, and a second-Region deploy of
``staging`` read us-west-2's secrets instead of its own. Issue
``issues/2026-12-15-fresh-deploy-refuses-stages-other-than-staging-prod/``.

The names here must match what ``stacks/ui_stack.py`` creates:
``cms-<stage>-demo-user-password`` and ``cms-<stage>-demo-persona-passwords``,
both in the UI stack's own Region (``self.region``).

FAIL-CLOSED CONTRACT
--------------------
- A stage that does not fully match ``STAGE_PATTERN`` raises ``StageConfigError``.
  The check is a full match: no surrounding whitespace, no upper case, no
  separators, no path characters.
- The Region is, in order: the explicit ``region`` argument, ``AWS_REGION``,
  ``AWS_DEFAULT_REGION``, then the legacy default for ``staging``/``prod`` only.
  Any other stage with no Region raises; a value that is not Region-shaped raises.
"""
from __future__ import annotations

import os
import re

# Lower-case letter, then 1-7 lower-case letters or digits: `dev`, `clean`,
# `staging`, `prod`, `qa2`. No `-`/`_`: the stage is embedded in stack, bucket,
# secret and IAM names, and `cms-<stage>-` is the prefix every teardown and
# inventory filter keys on, so a hyphen in the stage would make one stage's
# prefix match another's (`cms-dev-` vs `cms-dev-eu-`).
#
# Length budget (cross-region-namespace.md check 2): the longest stage-bearing
# S3 name is `cms-<stage>-storage-sovd-responses-<region>-<account>`
# (simulation_stack.py). 4 + stage + 24 + region(14, e.g. ap-northeast-1)
# + 1 + 12 <= 63 gives stage <= 8. A longer stage would pass here and fail at
# synth or CloudFormation. test_demo_stage_config.py re-derives this.
MAX_STAGE_LENGTH: int = 8
STAGE_PATTERN: re.Pattern[str] = re.compile(rf"[a-z][a-z0-9]{{1,{MAX_STAGE_LENGTH - 1}}}")

# Commercial, GovCloud and China Region names: `us-west-2`, `ap-northeast-1`,
# `us-gov-west-1`, `cn-north-1`.
REGION_PATTERN: re.Pattern[str] = re.compile(r"[a-z]{2}(-[a-z]+)+-\d{1,2}")

# Where staging and prod were deployed before the Region became an input. Used
# only when nothing names a Region, so existing standalone runs keep working.
LEGACY_DEFAULT_REGION: dict[str, str] = {
    "staging": "us-west-2",
    "prod": "us-east-1",
}


class StageConfigError(ValueError):
    """A malformed stage, or no usable Region."""


def validate_stage(stage: object) -> str:
    """Return *stage* unchanged if it is well-formed; raise ``StageConfigError``."""
    if not isinstance(stage, str) or not STAGE_PATTERN.fullmatch(stage):
        raise StageConfigError(
            f"Malformed DEPLOYMENT_STAGE={stage!r}. A stage is a lower-case "
            f"letter followed by 1-{MAX_STAGE_LENGTH - 1} lower-case letters or digits "
            f"(pattern {STAGE_PATTERN.pattern!r}), e.g. 'dev', 'staging', 'prod'. "
            "Failing closed."
        )
    return stage


def resolve_region(stage: str, region: str | None = None) -> str:
    """Return the Region holding *stage*'s demo secrets.

    *stage* must already be validated. Raises ``StageConfigError`` when no
    Region can be found for a stage without a legacy default, or when the value
    found is not Region-shaped.
    """
    source = "--region"
    value = region
    if not value:
        for env_name in ("AWS_REGION", "AWS_DEFAULT_REGION"):
            if os.environ.get(env_name):
                value, source = os.environ[env_name], env_name
                break
    if not value:
        value = LEGACY_DEFAULT_REGION.get(stage)
        source = "legacy default"
    if not value:
        raise StageConfigError(
            f"No Region for stage {stage!r}: pass --region or set AWS_REGION. "
            "Only 'staging' and 'prod' have a default. Failing closed."
        )
    if not REGION_PATTERN.fullmatch(value):
        raise StageConfigError(
            f"Malformed Region {value!r} (from {source}) for stage {stage!r}. "
            "Failing closed."
        )
    return value


def secret_names(stage: object) -> dict[str, str]:
    """Return ``{"solo_secret", "multi_secret"}`` for *stage* (validated)."""
    stage = validate_stage(stage)
    return {
        "solo_secret": f"cms-{stage}-demo-user-password",
        "multi_secret": f"cms-{stage}-demo-persona-passwords",
    }


def stage_config(stage: object, region: str | None = None) -> dict[str, str]:
    """Return ``{"region", "solo_secret", "multi_secret"}`` for *stage*.

    Raises ``StageConfigError`` on a malformed stage or no usable Region.
    """
    names = secret_names(stage)
    return {"region": resolve_region(stage, region), **names}  # type: ignore[arg-type]
