# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Local IoT policy evaluator for test assertions.

Evaluates whether an IoT action+resource pair is ALLOWED or DENIED by a policy
document using variable substitution and AWS IoT wildcard matching.

This is NOT a complete IoT Core simulation — it covers what the test suite needs:

  • Allow plus unconditioned Deny: an explicit Deny overrides every Allow. A
    conditioned Deny, ``NotAction`` or ``NotResource`` raises :exc:`PolicyEvalError`.
  • ``iot:AssumeRoleWithCertificate`` (SDV OTA S10) is accepted only as a
    statement's sole action on ``rolealias/`` resources; ``rolealias/`` resources
    are refused for every other action.
  • Normalises string or list ``Action`` fields with :func:`normalise_list`.
  • :func:`validate_document_structure` rejects ``'iot:*'`` because it is not one
    of the four concrete IoT actions; :func:`expand_actions` still expands it
    internally so scoping checks work correctly against mutant policies.
  • :func:`validate_document_structure` rejects any ``Condition`` except the exact
    ``{"Bool": {"iot:Connection.Thing.IsAttached": "true"}}`` on a Connect-only
    statement (W10).  A ``Condition`` on iot:Publish or iot:Subscribe restricts the
    grant in ways the evaluator cannot verify; if wrong (e.g. ``IsAttached=false``)
    the broker silently denies every publish/subscribe (reason-code-135).
  • Substitutes ``${iot:Connection.Thing.ThingName}`` and
    ``${iot:Connection.Thing.Attributes[vehicleId]}`` variables.
  • IoT ARN wildcard matching: ``'*'`` crosses ``'/'``, ``'?'`` matches one
    character. ``'#'`` and ``'+'`` are treated as literals — they have no special
    meaning in IoT policy resource ARNs
    (https://docs.aws.amazon.com/iot/latest/developerguide/pub-sub-policy.html).

Review findings addressed (spec FG1.3a, FG2.2):
  - C1: normalise_list + validate_document_structure catch iot:*, string Action,
    NotResource/NotAction mutants.
  - W4: check_right_hand_boundary catches trailing wildcard after a policy variable.
  - W5: evaluate() enables per-topic grant and cross-vehicle denial checks.
  - W10: validate_document_structure rejects any Condition except the exact
    IsAttached=true form on the Connect statement.

Usage::

    from iot_policy_eval import evaluate, validate_document_structure, PolicyEvalError

    result = evaluate(doc, "iot:Publish", concrete_arn, thing_name, vehicle_id)
    # → "ALLOW" or "DENY"
"""
from __future__ import annotations

import re
from typing import Any

# ── Constants ──────────────────────────────────────────────────────────────────

_THING_NAME_VAR = "${iot:Connection.Thing.ThingName}"
_VEHICLE_ID_VAR = "${iot:Connection.Thing.Attributes[vehicleId]}"

#: The four concrete IoT actions the scoped policy is permitted to use.
ALL_IOT_ACTIONS: frozenset[str] = frozenset(
    {"iot:Connect", "iot:Publish", "iot:Subscribe", "iot:Receive"}
)

#: SDV OTA S10: exchange the device certificate for credentials at a role alias.
#: Accepted only on ``rolealias/`` resources, and ``rolealias/`` resources only
#: for this action (:func:`validate_document_structure`).
ASSUME_ROLE_ACTION = "iot:AssumeRoleWithCertificate"

#: Every action :func:`validate_document_structure` accepts.
PERMITTED_ACTIONS: frozenset[str] = ALL_IOT_ACTIONS | {ASSUME_ROLE_ACTION}

_ROLE_ALIAS_RE = re.compile(r"^arn:aws:iot:[^:]*:[^:]*:rolealias/")

#: The three actions that must bind resources to the connecting vehicle.
SCOPED_ACTIONS: frozenset[str] = frozenset(
    {"iot:Publish", "iot:Subscribe", "iot:Receive"}
)

# Matches either policy variable in a resource ARN string.
_VAR_RE = re.compile(
    r"\$\{iot:Connection\.Thing\.(?:ThingName|Attributes\[vehicleId\])\}"
)

#: The one and only permitted Condition on the Connect statement (W10).
#: Any other Condition — including ``IsAttached=false`` or any Condition on a
#: non-Connect statement — is rejected by :func:`validate_document_structure` so
#: that :func:`evaluate` never returns ``'ALLOW'`` for a grant the broker denies.
_ALLOWED_CONNECT_CONDITION: dict = {
    "Bool": {"iot:Connection.Thing.IsAttached": "true"}
}


class PolicyEvalError(Exception):
    """Raised when a policy document violates a structural constraint."""


# ── Normalisation helpers ──────────────────────────────────────────────────────


def normalise_list(value: Any) -> list[str]:
    """Return *value* as a list of strings.

    Handles both the string form (``"iot:Publish"``) and the list form
    (``["iot:Publish", "iot:Receive"]``) — both are valid shapes in IoT
    policy documents.  The original scoping test used ``set(stmt.get("Action",
    []))`` which turns a string into a set of characters; this helper avoids
    that bug.
    """
    if isinstance(value, str):
        return [value]
    return list(value)


def expand_actions(raw_actions: list[str]) -> set[str]:
    """Expand ``'iot:*'`` to all four concrete actions and return the result set.

    Used in :func:`evaluate` and :func:`check_pub_recv_sub_scoping` to cover
    mutant policies that use ``iot:*`` without first running
    :func:`validate_document_structure`.
    """
    result: set[str] = set()
    for action in raw_actions:
        if action == "iot:*":
            result |= ALL_IOT_ACTIONS
        else:
            result.add(action)
    return result


# ── Structural validation ──────────────────────────────────────────────────────


def validate_document_structure(doc: dict) -> None:
    """Assert the document contains only Allow statements with known, concrete actions.

    Checks (spec § Design 1, review C1, W10):

    * ``Effect`` must be ``'Allow'``, or ``'Deny'`` without a ``Condition``.
    * No ``NotAction`` or ``NotResource`` key may appear.
    * Every action in ``Action`` must be one of the four concrete IoT actions;
      ``'iot:*'`` is explicitly rejected because it grants all four at once and
      would pass the scoping and wildcard tests even with a bare ``"Resource":
      ["*"]`` statement.
    * ``Condition`` (W10): if a statement carries a ``Condition`` key, the statement
      must be Connect-only (``iot:Connect`` is the sole action after normalisation),
      and the Condition must be exactly
      ``{"Bool": {"iot:Connection.Thing.IsAttached": "true"}}``.
      A ``Condition`` on iot:Publish or iot:Subscribe restricts the grant in ways
      this evaluator cannot verify; an incorrect Condition (e.g. ``IsAttached=false``
      or ``StringEquals iot:ClientId``) causes the broker to silently deny every
      publish or subscribe, producing reason-code-135 on every FWE connection.

    * ``Version`` must be ``"2012-10-17"`` (policy variables such as
      ``${iot:Connection.Thing.ThingName}`` are only substituted under that version).

    Raises :exc:`PolicyEvalError` on the first violation found.
    """
    if doc.get("Version") != "2012-10-17":
        raise PolicyEvalError(
            f"Version must be '2012-10-17' for policy variables to resolve; got {doc.get('Version')!r}"
        )
    for i, stmt in enumerate(doc.get("Statement", [])):
        effect = stmt.get("Effect")
        if effect not in ("Allow", "Deny"):
            raise PolicyEvalError(
                f"Statement {i}: Effect={effect!r}. "
                "Only 'Allow' and unconditioned 'Deny' are permitted in the scoped policy."
            )
        if effect == "Deny" and "Condition" in stmt:
            # A conditioned Deny holds only when its condition does, which this
            # evaluator cannot decide; treating it as always-on would report a
            # DENY the broker may not enforce.
            raise PolicyEvalError(
                f"Statement {i}: a Deny with a 'Condition' is not evaluable here; "
                "only unconditioned Deny statements are permitted."
            )
        if "NotAction" in stmt:
            raise PolicyEvalError(
                f"Statement {i}: 'NotAction' key is forbidden in the scoped policy. "
                "Use 'Action' with an explicit action list."
            )
        if "NotResource" in stmt:
            raise PolicyEvalError(
                f"Statement {i}: 'NotResource' key is forbidden in the scoped policy. "
                "Use 'Resource' with explicit resource ARNs."
            )
        actions = normalise_list(stmt.get("Action", []))
        for action in actions:
            if action not in PERMITTED_ACTIONS:
                raise PolicyEvalError(
                    f"Statement {i}: Action {action!r} is not in the allowed set "
                    f"{sorted(PERMITTED_ACTIONS)}. "
                    "'iot:*' is not permitted — use exact action names."
                )
        # S10: AssumeRoleWithCertificate is only meaningful on a role alias, and a
        # role alias only for that action. Mixing them in one statement would
        # grant the other action on the alias or the alias action on topics.
        resources = normalise_list(stmt.get("Resource", []))
        alias_resources = [r for r in resources if _ROLE_ALIAS_RE.match(r)]
        if ASSUME_ROLE_ACTION in actions:
            if actions != [ASSUME_ROLE_ACTION]:
                raise PolicyEvalError(
                    f"Statement {i}: {ASSUME_ROLE_ACTION!r} must be the statement's "
                    f"only action; got {actions!r}."
                )
            if not resources or len(alias_resources) != len(resources):
                raise PolicyEvalError(
                    f"Statement {i}: {ASSUME_ROLE_ACTION!r} is accepted only on "
                    f"'rolealias/' resources; got {resources!r}."
                )
        elif alias_resources:
            raise PolicyEvalError(
                f"Statement {i}: 'rolealias/' resources {alias_resources!r} are "
                f"accepted only for {ASSUME_ROLE_ACTION!r}; got actions {actions!r}."
            )
        # W10: Condition check — only the exact IsAttached=true form is permitted,
        # and only on a Connect-only statement.  Anything else (IsAttached=false,
        # iot:ClientId constraint, or a Condition on Publish/Subscribe/Receive)
        # restricts the grant in ways evaluate() cannot verify.
        if "Condition" in stmt:
            actions_set = set(normalise_list(stmt.get("Action", [])))
            if actions_set != {"iot:Connect"}:
                raise PolicyEvalError(
                    f"Statement {i}: 'Condition' is only permitted on Connect-only "
                    f"statements. This statement has actions "
                    f"{sorted(actions_set)!r}. A Condition on iot:Publish or "
                    f"iot:Subscribe restricts the grant in ways this evaluator "
                    f"cannot verify — if the Condition is wrong (e.g. "
                    f"IsAttached=false or StringEquals iot:ClientId), the broker "
                    f"silently denies every publish or subscribe (reason-code-135)."
                )
            if stmt["Condition"] != _ALLOWED_CONNECT_CONDITION:
                raise PolicyEvalError(
                    f"Statement {i}: Connect statement has Condition "
                    f"{stmt['Condition']!r} which is not the permitted form. "
                    f'Only {{"Bool": {{"iot:Connection.Thing.IsAttached": "true"}}}} '
                    f"is allowed. IsAttached=false refuses every client connection; "
                    f"any other key (e.g. StringEquals iot:ClientId) is unevaluable "
                    f"by the local evaluator and may silently restrict the grant."
                )


# ── Wildcard matching ─────────────────────────────────────────────────────────


def _iot_wildcard_match(pattern: str, value: str) -> bool:
    """Return ``True`` if IoT policy resource *pattern* matches concrete *value*.

    AWS IoT Core ARN wildcard semantics:
      ``'*'`` — matches any sequence of characters, including ``'/'``
      ``'?'`` — matches exactly one character

    ``'#'`` and ``'+'`` in the pattern are treated as literals because IoT policy
    resource ARNs follow topic-ARN syntax, not MQTT wildcard syntax.

    Uses ``re.fullmatch`` so the entire *value* must be covered.
    """
    # Escape regex metacharacters that are literals in IoT resource ARNs
    escaped = re.sub(r"[.+^${}()|[\]\\]", lambda m: "\\" + m.group(), pattern)
    # Convert IoT wildcards to regex equivalents
    regex = escaped.replace("*", ".*").replace("?", ".")
    return bool(re.fullmatch(regex, value))


# ── Variable substitution ─────────────────────────────────────────────────────


def substitute_variables(resource: str, thing_name: str, vehicle_id: str) -> str:
    """Return *resource* with IoT thing variables substituted by concrete values.

    Replaces ``${iot:Connection.Thing.ThingName}`` with *thing_name* and
    ``${iot:Connection.Thing.Attributes[vehicleId]}`` with *vehicle_id*.
    """
    result = resource.replace(_THING_NAME_VAR, thing_name)
    result = result.replace(_VEHICLE_ID_VAR, vehicle_id)
    return result


# ── Policy evaluation ─────────────────────────────────────────────────────────


def evaluate(
    doc: dict,
    action: str,
    concrete_resource: str,
    thing_name: str,
    vehicle_id: str,
) -> str:
    """Return ``'ALLOW'`` or ``'DENY'`` for *action* on *concrete_resource*.

    Substitutes *thing_name* / *vehicle_id* into policy variable ARNs for each
    statement, then returns ``'DENY'`` if any Deny statement matches *action* on
    *concrete_resource*, else ``'ALLOW'`` if any Allow statement matches, else
    ``'DENY'`` (implicit).

    Calls :func:`validate_document_structure` first — raises
    :exc:`PolicyEvalError` if the document contains a conditioned Deny /
    NotAction / NotResource / ``iot:*`` statement.

    Note: ``validate_document_structure`` runs first and rejects every
    ``Condition`` except ``IsAttached=true`` on the Connect statement, so any
    statement this function answers for is either unconditional or carries that
    one condition, which holds for an attached certificate.
    """
    validate_document_structure(doc)

    def _matches(stmt: dict) -> bool:
        expanded = expand_actions(normalise_list(stmt.get("Action", [])))
        if action not in expanded:
            return False  # this statement does not cover the requested action
        return any(
            _iot_wildcard_match(
                substitute_variables(pattern, thing_name, vehicle_id), concrete_resource
            )
            for pattern in normalise_list(stmt.get("Resource", []))
        )

    statements = doc.get("Statement", [])
    # Explicit Deny overrides every Allow, regardless of statement order.
    if any(s.get("Effect") == "Deny" and _matches(s) for s in statements):
        return "DENY"
    if any(s.get("Effect") == "Allow" and _matches(s) for s in statements):
        return "ALLOW"
    return "DENY"


# ── Right-hand boundary check (W4) ────────────────────────────────────────────


def check_right_hand_boundary(doc: dict) -> list[tuple[str, str]]:
    """Return ``(action_label, resource)`` pairs where a policy variable is
    followed by something other than ``'/'``, end-of-string, or ``'-sim'`` /
    ``'-sim-*'`` on a Connect-only statement.

    Review W4: ``topic/cms/commands/${...Attributes[vehicleId]}*`` matches other-
    vehicle prefixes (``VEH-TEST-001*`` satisfies ``VEH-TEST-0010``'s topics).
    Connect-only gets ``-sim`` and ``-sim-*`` because ``${ThingName}-sim`` and
    ``${ThingName}-sim-*`` are the client resources for the simulator processes
    (§ 5; issues/2026-10-08-sim-mqtt-duplicate-client-id). The literal ``-sim-``
    keeps the wildcard behind the thing name.
    """
    violations: list[tuple[str, str]] = []
    for stmt in doc.get("Statement", []):
        expanded = expand_actions(normalise_list(stmt.get("Action", [])))
        is_connect_only = expanded == {"iot:Connect"}
        action_label = "/".join(sorted(expanded))
        for resource in normalise_list(stmt.get("Resource", [])):
            for m in _VAR_RE.finditer(resource):
                after = resource[m.end():]
                if after == "" or after.startswith("/"):
                    continue  # end-of-string or path separator — OK
                if is_connect_only and after in ("-sim", "-sim-*"):
                    continue  # ThingName-sim / ThingName-sim-* on iot:Connect — OK
                # anything else is a violation
                violations.append((action_label, resource))
                break  # one violation per resource is enough
    return violations


# ── Scoping check for Pub/Sub/Recv (C1) ───────────────────────────────────────


def check_pub_recv_sub_scoping(doc: dict) -> list[tuple[list[str], str]]:
    """Return ``(covered_actions, resource)`` pairs where a Publish / Subscribe /
    Receive resource lacks any thing-scoped policy variable.

    Uses :func:`normalise_list` so a bare string ``Action`` — the shape that
    made the original ``test_all_pub_recv_sub_resources_scoped_to_vehicle`` miss
    the string-Action mutant — is handled correctly.
    """
    violations: list[tuple[list[str], str]] = []
    for stmt in doc.get("Statement", []):
        expanded = expand_actions(normalise_list(stmt.get("Action", [])))
        covered = sorted(expanded & SCOPED_ACTIONS)
        if not covered:
            continue
        for resource in normalise_list(stmt.get("Resource", [])):
            if _THING_NAME_VAR not in resource and _VEHICLE_ID_VAR not in resource:
                violations.append((covered, resource))
    return violations
