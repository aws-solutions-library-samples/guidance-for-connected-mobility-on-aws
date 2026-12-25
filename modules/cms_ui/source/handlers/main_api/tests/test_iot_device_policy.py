# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Failing test skeletons for ``iot_device_policy.render_device_policy`` — spec T1.3 (red phase).

``iot_device_policy.py`` does not yet exist (Group 2 T2.1 creates it).
The import is guarded with a try/except so pytest collects the tests without
collection errors; each test body calls ``_require_module()`` which calls
``pytest.fail()`` so failures are explicit, not AttributeErrors.

**FG1.3a additions** (review Cycle 1 — C1, W4, W5, Suggestions 7–8):

  C1  — ``test_all_pub_recv_sub_resources_scoped_to_vehicle`` now uses
         ``normalise_list`` + ``expand_actions`` so string Actions and ``iot:*``
         are not silently skipped.  New class ``TestDocumentStructure`` validates
         Effect, NotAction, NotResource, and action-set membership.

  W4  — ``TestPolicyVariableBoundary`` checks that nothing follows a policy
         variable except ``'/'``, ``'-sim'`` (Connect only), or end-of-string.

  W5  — ``TestGrantCoverage`` is parametrized over every § 2 topic; vehicle A's
         topics must be ALLOWED and vehicle B's must be DENIED using the local
         evaluator. Separate tests check ``topicfilter/`` for Subscribe and
         ``topic/`` for Publish/Receive.

  S7  — Dev and prod ingest tests gain anti-vacuity assertions (``cms_dev_`` and
         ``cms_prod_`` must each appear in their respective documents).

  S8  — The size test now computes size independently of ``policy_size`` so a
         broken helper cannot make the check pass vacuously.

**TestMutantRejection** (does not call ``render_device_policy`` — always green):
  Three mutants from review Cycle 1 are proven caught:
    1. ``"Action": ["iot:*"]`` on ``"Resource": ["*"]``
    2. String ``"Action": "iot:Publish"`` on ``"Resource": ["arn:.../topic/*"]``
    3. A ``NotResource`` statement

Run::

    cd modules/cms_ui/source/handlers/main_api
    python3 -m pytest tests/test_iot_device_policy.py -v
"""
from __future__ import annotations

import copy
import json
import os
import re
import sys

import pytest

# ── Path bootstrap ────────────────────────────────────────────────────────────
# tests/ → main_api/ (handler directory containing iot_device_policy.py)
_HANDLER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HANDLER_DIR)
sys.path.insert(0, _TESTS_DIR)

# ── Local evaluator import ────────────────────────────────────────────────────
# iot_policy_eval.py lives alongside this file and is always available.
from iot_policy_eval import (  # noqa: E402
    ALL_IOT_ACTIONS,
    PolicyEvalError,
    SCOPED_ACTIONS,
    check_pub_recv_sub_scoping,
    check_right_hand_boundary,
    evaluate,
    expand_actions,
    normalise_list,
    validate_document_structure,
)

# ── Guarded import ────────────────────────────────────────────────────────────
# The module under test does not exist yet.  Catch ImportError so pytest
# collects the test file (and marks every test FAILED) instead of refusing to
# collect it at all with a collection error.
try:
    from iot_device_policy import (  # type: ignore[import]
        LEGACY_POLICY_NAME,
        SCOPED_POLICY_NAME,
        SIM_POLICY_NAME,
        policy_size,
        render_device_policy,
        render_sim_policy,
    )
    _MODULE_MISSING = False
except ImportError:
    LEGACY_POLICY_NAME = None  # type: ignore[assignment]
    SCOPED_POLICY_NAME = None  # type: ignore[assignment]
    SIM_POLICY_NAME = None  # type: ignore[assignment]
    render_sim_policy = None  # type: ignore[assignment]
    policy_size = None  # type: ignore[assignment]
    render_device_policy = None  # type: ignore[assignment]
    _MODULE_MISSING = True


def _require_module() -> None:
    """Fail (not skip) with a clear pointer to the missing implementation."""
    if _MODULE_MISSING:
        pytest.fail(
            "iot_device_policy.py not found in the main_api handler directory. "
            "Implement it (Group 2 T2.1) to make these tests pass. "
            "Required exports: render_device_policy(stage), policy_size(doc), "
            "SCOPED_POLICY_NAME, LEGACY_POLICY_NAME."
        )


# ── Reference policy (inventory.md § 5) ──────────────────────────────────────
# Hand-written copy of the § 5 policy used by TestMutantRejection tests.
# These tests run without the module and are always GREEN.
_BASE_POLICY: dict = {
    "Version": "2012-10-17",
    "Statement": [
        {
            "Effect": "Allow",
            "Action": ["iot:Connect"],
            "Resource": [
                "arn:aws:iot:*:*:client/${iot:Connection.Thing.ThingName}",
                "arn:aws:iot:*:*:client/${iot:Connection.Thing.ThingName}-sim",
            ],
            "Condition": {
                "Bool": {"iot:Connection.Thing.IsAttached": "true"},
            },
        },
        {
            "Effect": "Allow",
            "Action": ["iot:Publish"],
            "Resource": [
                "arn:aws:iot:*:*:topic/$aws/rules/cms_staging_iot_msk_rule/${iot:Connection.Thing.Attributes[vehicleId]}",
                "arn:aws:iot:*:*:topic/$aws/rules/cms_staging_cs_product_meridian_ev_rule/${iot:Connection.Thing.Attributes[vehicleId]}",
                "arn:aws:iot:*:*:topic/cms/fleetwise/vehicles/${iot:Connection.Thing.ThingName}/*",
                "arn:aws:iot:*:*:topic/cms/commands/things/${iot:Connection.Thing.ThingName}/executions/*",
                "arn:aws:iot:*:*:topic/cms/commands/${iot:Connection.Thing.Attributes[vehicleId]}/response",
            ],
        },
        {
            "Effect": "Allow",
            "Action": ["iot:Subscribe"],
            "Resource": [
                "arn:aws:iot:*:*:topicfilter/cms/fleetwise/vehicles/${iot:Connection.Thing.ThingName}/*",
                "arn:aws:iot:*:*:topicfilter/cms/commands/things/${iot:Connection.Thing.ThingName}/executions/*",
                "arn:aws:iot:*:*:topicfilter/cms/commands/${iot:Connection.Thing.Attributes[vehicleId]}/request",
            ],
        },
        {
            "Effect": "Allow",
            "Action": ["iot:Receive"],
            "Resource": [
                "arn:aws:iot:*:*:topic/cms/fleetwise/vehicles/${iot:Connection.Thing.ThingName}/*",
                "arn:aws:iot:*:*:topic/cms/commands/things/${iot:Connection.Thing.ThingName}/executions/*",
                "arn:aws:iot:*:*:topic/cms/commands/${iot:Connection.Thing.Attributes[vehicleId]}/request",
            ],
        },
    ],
}

# ── Test vehicle identities ───────────────────────────────────────────────────
# Two synthetic vehicles — no overlap with any live staging thing name.
_THING_A = "VIN-TEST-AAAA-0001"
_VID_A = "VEH-TEST-A001"
_THING_B = "VIN-TEST-BBBB-0002"
_VID_B = "VEH-TEST-B002"
_ARN_PREFIX = "arn:aws:iot:us-west-2:000000000000:"


def _topic(path: str) -> str:
    return _ARN_PREFIX + "topic/" + path


def _topicfilter(path: str) -> str:
    return _ARN_PREFIX + "topicfilter/" + path


def _client(name: str) -> str:
    return _ARN_PREFIX + "client/" + name


# ── Grant test cases (inventory.md § 2) ──────────────────────────────────────
# Each tuple: (action, resource_for_A, resource_for_B).
# Vehicle A connecting (thing_name=_THING_A, vehicle_id=_VID_A):
#   resource_for_A → expect ALLOW
#   resource_for_B → expect DENY  (A's policy cannot reach B's topics)
_GRANT_CASES = [
    # --- iot:Connect --------------------------------------------------------
    pytest.param(
        "iot:Connect",
        _client(_THING_A),
        _client(_THING_B),
        id="connect-as-thing",
    ),
    # --- iot:Publish / FWE telemetry ----------------------------------------
    pytest.param(
        "iot:Publish",
        _topic(f"cms/fleetwise/vehicles/{_THING_A}/signals"),
        _topic(f"cms/fleetwise/vehicles/{_THING_B}/signals"),
        id="publish-fwe-signals",
    ),
    pytest.param(
        "iot:Publish",
        _topic(f"cms/fleetwise/vehicles/{_THING_A}/checkins"),
        _topic(f"cms/fleetwise/vehicles/{_THING_B}/checkins"),
        id="publish-fwe-checkins",
    ),
    pytest.param(
        "iot:Publish",
        _topic(f"cms/fleetwise/vehicles/{_THING_A}/last_known_states/data"),
        _topic(f"cms/fleetwise/vehicles/{_THING_B}/last_known_states/data"),
        id="publish-lks-data",
    ),
    # --- iot:Publish / FWE commands response --------------------------------
    pytest.param(
        "iot:Publish",
        _topic(f"cms/commands/things/{_THING_A}/executions/job-123/response/protobuf"),
        _topic(f"cms/commands/things/{_THING_B}/executions/job-123/response/protobuf"),
        id="publish-cmd-response",
    ),
    pytest.param(
        "iot:Publish",
        _topic(f"cms/commands/things/{_THING_A}/executions/exec-456/sovd/response"),
        _topic(f"cms/commands/things/{_THING_B}/executions/exec-456/sovd/response"),
        id="publish-sovd-response",
    ),
    # --- iot:Publish / simulator --------------------------------------------
    pytest.param(
        "iot:Publish",
        _topic(f"cms/commands/{_VID_A}/response"),
        _topic(f"cms/commands/{_VID_B}/response"),
        id="publish-actuator-response",
    ),
    # Note: basic-ingest entries are stage-specific (rule names contain the stage).
    # They are tested per-stage in TestGrantCoverage.test_basic_ingest_*_scoped_to_vehicle
    # so that dev and prod parametrize iterations use the correct rule name.
    # --- iot:Subscribe / FWE collection_schemes, decoder_manifests, LKS ----
    pytest.param(
        "iot:Subscribe",
        _topicfilter(f"cms/fleetwise/vehicles/{_THING_A}/collection_schemes"),
        _topicfilter(f"cms/fleetwise/vehicles/{_THING_B}/collection_schemes"),
        id="subscribe-fwe-collection-schemes",
    ),
    pytest.param(
        "iot:Subscribe",
        _topicfilter(f"cms/fleetwise/vehicles/{_THING_A}/decoder_manifests"),
        _topicfilter(f"cms/fleetwise/vehicles/{_THING_B}/decoder_manifests"),
        id="subscribe-fwe-decoder-manifests",
    ),
    pytest.param(
        "iot:Subscribe",
        _topicfilter(f"cms/fleetwise/vehicles/{_THING_A}/last_known_states/config"),
        _topicfilter(f"cms/fleetwise/vehicles/{_THING_B}/last_known_states/config"),
        id="subscribe-lks-config",
    ),
    # + and # in topicfilter/ resources are literals in IoT policy ARNs;
    # FWE subscribes to executions/+/... which IoT Core checks against the
    # topicfilter ARN with literal '+'.
    pytest.param(
        "iot:Subscribe",
        _topicfilter(f"cms/commands/things/{_THING_A}/executions/+/request/protobuf"),
        _topicfilter(f"cms/commands/things/{_THING_B}/executions/+/request/protobuf"),
        id="subscribe-cmd-request",
    ),
    pytest.param(
        "iot:Subscribe",
        _topicfilter(f"cms/commands/things/{_THING_A}/executions/+/sovd/request"),
        _topicfilter(f"cms/commands/things/{_THING_B}/executions/+/sovd/request"),
        id="subscribe-sovd-request",
    ),
    pytest.param(
        "iot:Subscribe",
        _topicfilter(f"cms/commands/{_VID_A}/request"),
        _topicfilter(f"cms/commands/{_VID_B}/request"),
        id="subscribe-actuator-request",
    ),
    # --- iot:Receive / FWE --------------------------------------------------
    pytest.param(
        "iot:Receive",
        _topic(f"cms/fleetwise/vehicles/{_THING_A}/collection_schemes"),
        _topic(f"cms/fleetwise/vehicles/{_THING_B}/collection_schemes"),
        id="receive-fwe-collection-schemes",
    ),
    pytest.param(
        "iot:Receive",
        _topic(f"cms/fleetwise/vehicles/{_THING_A}/decoder_manifests"),
        _topic(f"cms/fleetwise/vehicles/{_THING_B}/decoder_manifests"),
        id="receive-fwe-decoder-manifests",
    ),
    pytest.param(
        "iot:Receive",
        _topic(f"cms/fleetwise/vehicles/{_THING_A}/last_known_states/config"),
        _topic(f"cms/fleetwise/vehicles/{_THING_B}/last_known_states/config"),
        id="receive-lks-config",
    ),
    pytest.param(
        "iot:Receive",
        _topic(f"cms/commands/things/{_THING_A}/executions/job-987/request/protobuf"),
        _topic(f"cms/commands/things/{_THING_B}/executions/job-987/request/protobuf"),
        id="receive-cmd-request",
    ),
    pytest.param(
        "iot:Receive",
        _topic(f"cms/commands/things/{_THING_A}/executions/sess-789/sovd/request"),
        _topic(f"cms/commands/things/{_THING_B}/executions/sess-789/sovd/request"),
        id="receive-sovd-request",
    ),
    pytest.param(
        "iot:Receive",
        _topic(f"cms/commands/{_VID_A}/request"),
        _topic(f"cms/commands/{_VID_B}/request"),
        id="receive-actuator-request",
    ),
]


# ── TestPolicyDocumentShape ───────────────────────────────────────────────────

class TestPolicyDocumentShape:
    """Spec § Constraints + Design 1 — structural guarantees on the rendered document."""

    @pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
    def test_policy_size_within_2048_chars(self, stage):
        """AWS IoT policy documents must be under 2048 non-whitespace characters.

        Spec constraint: "An AWS IoT policy document is at most 2048 characters
        excluding whitespace (AWS IoT Core quotas). Test-enforced." T1.1 measured
        the boundary live: 2047 is accepted and exactly 2048 is rejected
        ("size exceeds hard limit (2048)"), so the assertion is strict.

        S8: size is also computed independently so a broken ``policy_size``
        helper cannot make this check pass vacuously.
        """
        _require_module()
        doc = render_device_policy(stage)
        size = policy_size(doc)
        # S8 — independent computation; do not delegate to the module helper alone
        independent_size = len("".join(json.dumps(doc).split()))
        assert size < 2048, (
            f"[{stage}] Policy document is {size} non-whitespace characters; "
            f"AWS IoT Core rejects 2048 and above. Shorten resource ARNs "
            f"(use arn:aws:iot:*:*:) or merge overlapping subtrees."
        )
        assert independent_size < 2048, (
            f"[{stage}] Independent size computation gives {independent_size} "
            f"non-whitespace characters; the policy_size() helper returned {size}. "
            f"AWS IoT Core rejects documents at exactly 2048 characters."
        )

    def test_no_mqtt_wildcards_in_resources(self):
        """No resource may contain the MQTT wildcards '#' or '+'.

        AWS IoT policies treat '#' and '+' in resource ARNs as literal characters,
        not wildcards (developerguide/pub-sub-policy.html). A resource such as
        'topicfilter/cms/jobs/things/${...}/#' therefore authorizes only a
        subscription to a filter that literally ends in '#', and refuses FWE's
        real filters (e.g. '.../executions/+/request/protobuf'), which is the
        reason-code-135 failure this spec must not reintroduce. Use '*'.
        """
        _require_module()
        for stage in ("dev", "staging", "prod"):
            doc = render_device_policy(stage)
            for stmt in doc["Statement"]:
                for resource in normalise_list(stmt.get("Resource", [])):
                    assert "#" not in resource and "+" not in resource, (
                        f"[{stage}] Resource {resource!r} contains an MQTT wildcard; "
                        f"IoT policies treat it as a literal character. Use '*'."
                    )

    @pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
    def test_connect_resources_are_exactly_the_thing(self, stage):
        """iot:Connect in the scoped policy MUST allow exactly ``client/<thing>``.

        issues/2026-12-17-device-policy-sim-client-ids-any-cert: the ``-sim`` and
        ``-sim-*`` client IDs moved to CMS-Vehicle-IoT-Policy-Sim, which only
        certificates whose key CMS stores for a simulator hold. With them here,
        anyone holding a car's certificate could open a second session beside the car.
        """
        _require_module()
        doc = render_device_policy(stage)
        connect_resources: list[str] = []
        for stmt in doc["Statement"]:
            actions = normalise_list(stmt.get("Action", []))
            if "iot:Connect" in actions:
                connect_resources.extend(normalise_list(stmt.get("Resource", [])))

        thing_var = "${iot:Connection.Thing.ThingName}"
        expected = [f"arn:aws:iot:*:*:client/{thing_var}"]
        assert set(connect_resources) == set(expected) and len(connect_resources) == 1, (
            f"[{stage}] iot:Connect resources must be exactly {expected}, "
            f"got {connect_resources}"
        )

    @pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
    def test_connect_has_is_attached_condition(self, stage):
        """Every iot:Connect statement must carry IsAttached = true.

        Spec Design 2:
          "...with condition iot:Connection.Thing.IsAttached = true."
        Without this guard an unattached certificate can still connect as long as
        client ID happens to match a thing name.
        """
        _require_module()
        doc = render_device_policy(stage)
        connect_stmts = [
            s for s in doc["Statement"]
            if "iot:Connect" in normalise_list(s.get("Action", []))
        ]
        assert connect_stmts, (
            f"[{stage}] No statement with iot:Connect action found in policy."
        )

        for stmt in connect_stmts:
            condition = stmt.get("Condition", {})
            # Only the Bool form is accepted, matching validate_document_structure.
            attached_val = condition.get("Bool", {}).get("iot:Connection.Thing.IsAttached")
            assert attached_val == "true", (
                f"[{stage}] Connect statement lacks iot:Connection.Thing.IsAttached = true. "
                f"Got Condition = {condition!r}. "
                f"This allows unattached certificates to connect."
            )

    @pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
    def test_all_pub_recv_sub_resources_scoped_to_vehicle(self, stage):
        """Every Publish / Receive / Subscribe resource must bind to the connecting vehicle.

        Spec Design 2 + constraint:
        Each resource must contain ${iot:Connection.Thing.ThingName} or
        ${iot:Connection.Thing.Attributes[vehicleId]}; bare prefix wildcards
        allow cross-vehicle access.

        FG2.2 S3 fix: delegates to ``check_pub_recv_sub_scoping`` instead of a
        private copy of the loop.  This ensures the same helper used in
        ``TestMutantRejection`` is the one running on the rendered document, so
        a mutant that evades the helper evades both.
        """
        _require_module()
        doc = render_device_policy(stage)
        violations = check_pub_recv_sub_scoping(doc)
        assert not violations, (
            f"[{stage}] Pub/Recv/Sub resources without a thing-scoped variable: "
            f"{violations}. Each resource in Publish / Receive / Subscribe actions "
            f"must contain ${{iot:Connection.Thing.ThingName}} or "
            f"${{iot:Connection.Thing.Attributes[vehicleId]}} to prevent cross-vehicle "
            f"access. A resource like 'topic/cms/*' allows any vehicle to reach "
            f"another vehicle's topics."
        )

    @pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
    def test_no_wildcard_before_policy_variable(self, stage):
        """No resource may carry '*' in the path segment before a policy variable.

        Spec constraint:
          "In IoT policy resources * crosses /, so a resource like
           topic/cms/*/${iot:Connection.Thing.ThingName}/* would admit topics
           where another vehicle's identifier precedes the caller's. Every
           scoped resource puts the policy variable in a fixed position after
           a literal prefix. Test-enforced."
        """
        _require_module()
        doc = render_device_policy(stage)
        var_re = re.compile(r"\$\{iot:Connection\.Thing\.")

        for stmt in doc["Statement"]:
            for resource in normalise_list(stmt.get("Resource", [])):
                # Strip the ARN prefix (up to the 6th colon) to get the path portion
                parts = resource.split(":", 5)
                path = parts[-1] if len(parts) == 6 else resource
                m = var_re.search(path)
                if m:
                    prefix = path[: m.start()]
                    assert "*" not in prefix, (
                        f"[{stage}] Resource {resource!r} has a wildcard before "
                        f"the policy variable. The wildcard crosses '/' boundaries "
                        f"and allows another vehicle's segment to satisfy the match."
                    )

    @pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
    def test_no_overbroad_wildcard_resources(self, stage):
        """The catch-all resources from the legacy policy must be absent.

        Spec Design constraint: attaching the scoped policy replaces the broad
        prefix wildcards with per-vehicle bindings.  The forbidden set is the
        exact set used by the legacy CMS-Vehicle-IoT-Policy.

        FG2.2: parametrized over all stages so a mutant that adds topic/cms/* to
        the prod document only (which passed all 71 staging-only tests) is caught.
        """
        _require_module()
        doc = render_device_policy(stage)
        forbidden = {
            "arn:aws:iot:*:*:topic/cms/*",
            "arn:aws:iot:*:*:topicfilter/cms/*",
            "arn:aws:iot:*:*:topic/fleet/*",
            "arn:aws:iot:*:*:topicfilter/fleet/*",
            "arn:aws:iot:*:*:client/*",
        }
        found = [
            r
            for stmt in doc["Statement"]
            for r in normalise_list(stmt.get("Resource", []))
            if r in forbidden
        ]
        assert not found, (
            f"[{stage}] Overbroad wildcard resources still present in the scoped policy: "
            f"{found}. These allow cross-vehicle access."
        )


# ── TestDocumentStructure (C1) ────────────────────────────────────────────────

@pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
class TestDocumentStructure:
    """Policy documents must have Allow-only statements with known, concrete actions.

    Review C1: three mutants (``iot:*`` on ``*``; string Action on ``topic/*``;
    ``NotResource``) all passed the original 14 tests because:
      • ``set(stmt.get("Action", []))`` on a string gives chars, not actions;
      • ``iot:*`` matched none of the literal action filters;
      • ``NotResource`` was never read.
    These four tests + the C1 fix to ``test_all_pub_recv_sub_resources_scoped_to_vehicle``
    close the gaps.

    FG2.2: parametrized over dev, staging and prod so a structural mutant that
    only appears in a non-staging document is caught.
    """

    def test_effects_are_allow_except_the_own_offer_deny(self, stage):
        """Every statement is Effect: Allow except exactly one unconditioned Deny.

        SDV OTA S12: that Deny's only action is iot:Publish and its only resource
        the car's own offer topic, carving it out of the vehicles/<thing>/*
        Publish grant. Any other Deny would be a logic error in this policy.
        """
        _require_module()
        doc = render_device_policy(stage)
        denies = []
        for i, stmt in enumerate(doc["Statement"]):
            effect = stmt.get("Effect")
            assert effect in ("Allow", "Deny"), (
                f"[{stage}] Statement {i} has Effect={effect!r}."
            )
            if effect == "Deny":
                denies.append(stmt)
        assert len(denies) == 1, f"[{stage}] expected exactly one Deny, got {denies!r}"
        deny = denies[0]
        assert set(deny) == {"Effect", "Action", "Resource"}, (
            f"[{stage}] the Deny must be unconditioned with plain Action/Resource: {deny!r}"
        )
        assert normalise_list(deny["Action"]) == ["iot:Publish"]
        assert normalise_list(deny["Resource"]) == [
            "arn:aws:iot:*:*:topic/cms/fleetwise/vehicles/${iot:Connection.Thing.ThingName}/ota/offer"
        ]

    def test_no_not_action_statements(self, stage):
        """No statement may use the 'NotAction' key.

        A ``NotAction`` statement denies all actions EXCEPT those listed,
        effectively granting everything the policy designer did not think of.
        It would pass all resource-scoping tests because those tests iterate
        ``stmt.get("Action", [])`` which returns ``[]`` when only ``NotAction``
        is present.
        """
        _require_module()
        doc = render_device_policy(stage)
        for i, stmt in enumerate(doc["Statement"]):
            assert "NotAction" not in stmt, (
                f"[{stage}] Statement {i} contains 'NotAction'. "
                "The scoped policy must use explicit 'Action' lists only."
            )

    def test_no_not_resource_statements(self, stage):
        """No statement may use the 'NotResource' key.

        Review C1 mutant: an extra statement ``{"Action": ["iot:Publish"],
        "NotResource": ["arn:aws:iot:*:*:topic/cms/*"]}`` passed all 14 original
        tests because ``stmt.get("Resource", [])`` returns ``[]`` when only
        ``NotResource`` is present — the scoping loop never executed.
        A ``NotResource`` policy authorizes every resource EXCEPT those listed.
        """
        _require_module()
        doc = render_device_policy(stage)
        for i, stmt in enumerate(doc["Statement"]):
            assert "NotResource" not in stmt, (
                f"[{stage}] Statement {i} contains 'NotResource'. "
                "The scoped policy must use explicit 'Resource' ARNs only."
            )

    def test_all_actions_in_allowed_set(self, stage):
        """Every Action must be iot:Connect / iot:Publish / iot:Subscribe / iot:Receive,
        or iot:AssumeRoleWithCertificate (SDV OTA S10) on rolealias/ resources only.

        Review C1 mutant: an extra statement ``{"Action": ["iot:*"], "Resource":
        ["*"]}`` passed all 14 original tests.  ``validate_document_structure``
        rejects ``iot:*`` and any other non-concrete action, and now also rejects
        any ``Condition`` except the exact IsAttached=true form on the Connect
        statement (W10).
        """
        _require_module()
        doc = render_device_policy(stage)
        try:
            validate_document_structure(doc)
        except PolicyEvalError as exc:
            pytest.fail(
                f"render_device_policy({stage!r}) returned a structurally invalid "
                f"document: {exc}"
            )
        actions = {a for s in doc["Statement"] for a in normalise_list(s.get("Action", []))}
        assert actions <= {
            "iot:Connect", "iot:Publish", "iot:Subscribe", "iot:Receive",
            "iot:AssumeRoleWithCertificate",
        }, f"[{stage}] unexpected actions {sorted(actions)}"


# ── TestPolicyVariableBoundary (W4) ───────────────────────────────────────────

@pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
class TestPolicyVariableBoundary:
    """Nothing may follow a policy variable except '/', '-sim' (Connect only),
    or end-of-string.

    Review W4: the mutant
    ``topic/cms/commands/${iot:Connection.Thing.Attributes[vehicleId]}*`` passed
    all 14 original tests.  With vehicleIds like ``VEH-TEST-001``, the
    wildcard suffix means ``VEH-TEST-001*`` also matches ``VEH-TEST-0010``'s topics,
    which is cross-vehicle reach through a prefix — the same property the
    no-wildcard-before test guards from the other side.

    FG2.2: parametrized over dev, staging and prod.
    """

    def test_nothing_follows_variable_except_slash_sim_or_end(self, stage):
        """Every policy variable in a resource must be at a fixed boundary position.

        Allowed suffixes after a policy variable:
          • end of string (e.g. ``.../${vehicleId}``)
          • ``/`` followed by any path segment (e.g. ``.../${ThingName}/executions/*``)
          • ``-sim`` or ``-sim-*`` on a Connect-only statement (the
            ``${ThingName}-sim`` and ``${ThingName}-sim-*`` client resources;
            the literal ``-sim-`` keeps the wildcard behind the thing name)

        Anything else — particularly ``*`` — must be refused.
        """
        _require_module()
        doc = render_device_policy(stage)
        violations = check_right_hand_boundary(doc)
        assert not violations, (
            f"[{stage}] Policy variables with forbidden suffixes: {violations}. "
            f"A wildcard after a variable (e.g. '${{vehicleId}}*') creates a "
            f"prefix that matches other vehicles (VEH-TEST-001* matches VEH-TEST-0010). "
            f"Allowed suffixes: '/', '-sim' or '-sim-*' (Connect only), or end-of-string."
        )

    def test_connect_client_ids_next_to_the_sim_forms_are_denied(self, stage):
        """Client IDs that only resemble A's three forms are refused for A.

        Guards the boundary from the evaluator side: ``-sim-*`` must not turn
        into ``-sim*`` (which would admit ``<thing>-simX``) or ``*``. Evaluated
        against a certificate holding both CMS device policies.
        """
        _require_module()
        doc = _both_policies(stage)
        for cid in (f"{_THING_A}-simX", f"{_THING_A}-sim2a6459f0", f"{_THING_A}X",
                    f"{_THING_A}-si", f"X{_THING_A}-sim-1", "random-123"):
            result = evaluate(doc, "iot:Connect", _client(cid), _THING_A, _VID_A)
            assert result == "DENY", (
                f"[{stage}] Connect as {cid!r} should be DENY for {_THING_A}, got {result!r}"
            )


def _both_policies(stage: str) -> dict:
    """One document holding the statements of both CMS device policies (a simulated car's certificate)."""
    return {
        "Version": "2012-10-17",
        "Statement": render_device_policy(stage)["Statement"] + render_sim_policy(stage)["Statement"],
    }


_SIM_CONNECT = {
    "arn:aws:iot:*:*:client/${iot:Connection.Thing.ThingName}-sim",
    "arn:aws:iot:*:*:client/${iot:Connection.Thing.ThingName}-sim-*",
}
_SIM_CLIENT_IDS = (f"{_THING_A}-sim", f"{_THING_A}-sim-2a6459f0")


# ── TestSimPolicy (issue 2026-12-17-device-policy-sim-client-ids-any-cert) ────

@pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
class TestSimPolicy:
    """CMS-Vehicle-IoT-Policy-Sim grants only the simulator client IDs, and the
    scoped policy no longer does."""

    def test_name(self, stage):
        _require_module()
        assert SIM_POLICY_NAME == "CMS-Vehicle-IoT-Policy-Sim"

    def test_only_connect_on_exactly_the_two_sim_resources_with_is_attached(self, stage):
        _require_module()
        doc = render_sim_policy(stage)
        assert doc["Version"] == "2012-10-17"
        assert len(doc["Statement"]) == 1, doc
        (stmt,) = doc["Statement"]
        assert set(stmt) == {"Effect", "Action", "Resource", "Condition"}, stmt
        assert stmt["Effect"] == "Allow"
        assert normalise_list(stmt["Action"]) == ["iot:Connect"]
        resources = normalise_list(stmt["Resource"])
        assert set(resources) == _SIM_CONNECT and len(resources) == 2, resources
        assert stmt["Condition"] == {"Bool": {"iot:Connection.Thing.IsAttached": "true"}}
        validate_document_structure(doc)
        assert check_right_hand_boundary(doc) == []

    def test_size_under_the_ceiling(self, stage):
        _require_module()
        doc = render_sim_policy(stage)
        assert policy_size(doc) < 2047
        assert len("".join(json.dumps(doc).split())) < 2047

    def test_scoped_policy_alone_refuses_the_sim_client_ids(self, stage):
        """A certificate that holds only the scoped policy (e.g. an SDV car) cannot
        connect as <thing>-sim or <thing>-sim-<run>."""
        _require_module()
        doc = render_device_policy(stage)
        for cid in _SIM_CLIENT_IDS:
            assert evaluate(doc, "iot:Connect", _client(cid), _THING_A, _VID_A) == "DENY", cid

    def test_sim_policy_allows_own_sim_ids_and_refuses_others(self, stage):
        _require_module()
        doc = _both_policies(stage)
        for cid in _SIM_CLIENT_IDS:
            assert evaluate(doc, "iot:Connect", _client(cid), _THING_A, _VID_A) == "ALLOW", cid
            other = cid.replace(_THING_A, _THING_B)
            assert evaluate(doc, "iot:Connect", _client(other), _THING_A, _VID_A) == "DENY", other
        assert evaluate(doc, "iot:Connect", _client(_THING_A), _THING_A, _VID_A) == "ALLOW"

    def test_sim_policy_grants_no_topic_access(self, stage):
        _require_module()
        doc = render_sim_policy(stage)
        for action in ("iot:Publish", "iot:Subscribe", "iot:Receive"):
            assert evaluate(
                doc, action, _topic(f"cms/fleetwise/vehicles/{_THING_A}/signals"), _THING_A, _VID_A
            ) == "DENY", action


# ── TestGrantCoverage (W5) ────────────────────────────────────────────────────

class TestGrantCoverage:
    """The policy must ALLOW vehicle A's own topics and DENY vehicle B's topics.

    Review W5: removing the fleetwise Subscribe resource, or switching Subscribe
    resources from ``topicfilter/`` to ``topic/``, passed all 14 original tests.
    Either change causes MQTT reason-code-135 on FWE's real subscriptions (spec
    Risk 1).  These tests close that gap using the local evaluator.

    Topics are drawn from ``inventory.md`` § 2 (every topic used by the deployed
    build).  Basic-ingest topics contain stage-specific rule names and are tested
    separately in ``test_basic_ingest_*_scoped_to_vehicle`` to avoid baking
    ``cms_staging_`` into the parametrize list for dev/prod iterations.

    FG2.2: parametrized over dev, staging and prod.
    """

    @pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
    @pytest.mark.parametrize("action,resource_a,resource_b", _GRANT_CASES)
    def test_vehicle_a_allowed_on_own_topics(
        self, stage: str, action: str, resource_a: str, resource_b: str
    ):
        """Vehicle A's concrete topics must be ALLOWED when A is connecting."""
        _require_module()
        doc = render_device_policy(stage)
        result = evaluate(doc, action, resource_a, _THING_A, _VID_A)
        assert result == "ALLOW", (
            f"[{stage}][{action}] Vehicle A's resource {resource_a!r} should be "
            f"ALLOW but got {result!r}. "
            f"The policy is missing a resource that covers this topic. "
            f"FWE will receive reason-code-135 on the next connection attempt."
        )

    @pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
    @pytest.mark.parametrize("action,resource_a,resource_b", _GRANT_CASES)
    def test_vehicle_b_denied_on_vehicle_a_topics(
        self, stage: str, action: str, resource_a: str, resource_b: str
    ):
        """Vehicle B's topics must be DENIED when vehicle A is connecting.

        This verifies that thing-variable substitution actually scopes the
        resource to vehicle A only, not to all vehicles.
        """
        _require_module()
        doc = render_device_policy(stage)
        # A's identity is being evaluated; the resource belongs to B → cross-vehicle
        result = evaluate(doc, action, resource_b, _THING_A, _VID_A)
        assert result == "DENY", (
            f"[{stage}][{action}] Vehicle B's resource {resource_b!r} should be "
            f"DENY when vehicle A is connecting, but got {result!r}. "
            f"The policy grants cross-vehicle access."
        )

    @pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
    def test_own_ota_offer_publish_denied_status_and_inventory_allowed(self, stage: str):
        """SDV OTA S12: the explicit Deny beats the vehicles/<thing>/* Publish
        Allow for the car's own offer topic only; status and inventory stay allowed."""
        _require_module()
        doc = render_device_policy(stage)
        base = f"cms/fleetwise/vehicles/{_THING_A}/ota/"
        assert evaluate(doc, "iot:Publish", _topic(base + "offer"), _THING_A, _VID_A) == "DENY", (
            f"[{stage}] a car must never publish its own OTA offer"
        )
        for leaf in ("status", "inventory"):
            assert evaluate(doc, "iot:Publish", _topic(base + leaf), _THING_A, _VID_A) == "ALLOW", (
                f"[{stage}] the car's own ota/{leaf} publish must stay allowed"
            )

    @pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
    def test_basic_ingest_msk_scoped_to_vehicle(self, stage: str):
        """Basic-ingest MSK rule topics are ALLOWED for the connecting vehicle only.

        The rule name contains the stage (``cms_{stage}_iot_msk_rule``) so these
        cases are separated from ``_GRANT_CASES`` to avoid baking staging-specific
        strings into dev/prod test iterations.
        """
        _require_module()
        doc = render_device_policy(stage)
        resource_a = _topic(f"$aws/rules/cms_{stage}_iot_msk_rule/{_VID_A}")
        resource_b = _topic(f"$aws/rules/cms_{stage}_iot_msk_rule/{_VID_B}")
        assert evaluate(doc, "iot:Publish", resource_a, _THING_A, _VID_A) == "ALLOW", (
            f"[{stage}] Vehicle A's basic-ingest resource {resource_a!r} should be "
            f"ALLOW but was DENY. The policy is missing the MSK ingest resource."
        )
        assert evaluate(doc, "iot:Publish", resource_b, _THING_A, _VID_A) == "DENY", (
            f"[{stage}] Vehicle B's basic-ingest resource {resource_b!r} should be "
            f"DENY when A is connecting, but was ALLOW — cross-vehicle basic-ingest."
        )

    @pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
    def test_basic_ingest_cs_product_scoped_to_vehicle(self, stage: str):
        """Basic-ingest CS product rule topics are ALLOWED for the connecting vehicle only.

        Uses ``cms_{stage}_cs_product_meridian_ev_rule``, the cloud-telemetry
        ingest rule (§ 4a VIN ...0013 / MRDN0000000000013 which uses cloud-telemetry
        dataSource).
        """
        _require_module()
        doc = render_device_policy(stage)
        resource_a = _topic(
            f"$aws/rules/cms_{stage}_cs_product_meridian_ev_rule/{_VID_A}"
        )
        resource_b = _topic(
            f"$aws/rules/cms_{stage}_cs_product_meridian_ev_rule/{_VID_B}"
        )
        assert evaluate(doc, "iot:Publish", resource_a, _THING_A, _VID_A) == "ALLOW", (
            f"[{stage}] Vehicle A's CS product basic-ingest {resource_a!r} should be "
            f"ALLOW but was DENY."
        )
        assert evaluate(doc, "iot:Publish", resource_b, _THING_A, _VID_A) == "DENY", (
            f"[{stage}] Vehicle B's CS product basic-ingest {resource_b!r} should be "
            f"DENY when A is connecting, but was ALLOW — cross-vehicle basic-ingest."
        )

    @pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
    def test_subscribe_resources_use_topicfilter_prefix(self, stage: str):
        """All iot:Subscribe resources must use the ``topicfilter/`` ARN prefix.

        Review W5: switching Subscribe resources from ``topicfilter/`` to
        ``topic/`` passed all 14 original tests. AWS IoT Core checks
        ``topicfilter/`` for Subscribe authorisation; a ``topic/`` resource
        silently refuses every Subscribe call.
        """
        _require_module()
        doc = render_device_policy(stage)
        for stmt in doc["Statement"]:
            expanded = expand_actions(normalise_list(stmt.get("Action", [])))
            if "iot:Subscribe" not in expanded:
                continue
            for resource in normalise_list(stmt.get("Resource", [])):
                # Strip the ARN prefix (everything up to and including the 6th colon)
                parts = resource.split(":", 5)
                path = parts[-1] if len(parts) == 6 else resource
                assert path.startswith("topicfilter/"), (
                    f"[{stage}] Subscribe resource {resource!r} uses 'topic/' instead "
                    f"of 'topicfilter/'. IoT Core checks 'topicfilter/' for Subscribe; "
                    f"a 'topic/' resource never authorizes a Subscribe call and "
                    f"causes reason-code-135 on every FWE subscription attempt."
                )

    @pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
    def test_publish_receive_resources_use_topic_prefix(self, stage: str):
        """All iot:Publish and iot:Receive resources must use the ``topic/`` ARN prefix.

        Review W5: the symmetric check — a Publish or Receive resource that
        accidentally uses ``topicfilter/`` would never authorize the operation.
        This covers both FWE telemetry/commands resources and basic-ingest ARNs
        (``topic/$aws/rules/.../``).
        """
        _require_module()
        doc = render_device_policy(stage)
        for stmt in doc["Statement"]:
            expanded = expand_actions(normalise_list(stmt.get("Action", [])))
            if not ({"iot:Publish", "iot:Receive"} & expanded):
                continue
            for resource in normalise_list(stmt.get("Resource", [])):
                parts = resource.split(":", 5)
                path = parts[-1] if len(parts) == 6 else resource
                assert path.startswith("topic/"), (
                    f"[{stage}] Publish/Receive resource {resource!r} does not start "
                    f"with 'topic/'. IoT Core checks 'topic/' for Publish/Receive; "
                    f"a 'topicfilter/' resource silently refuses these actions."
                )



# ── TestBasicIngestStageIsolation ─────────────────────────────────────────────

class TestBasicIngestStageIsolation:
    """Basic-ingest rule ARNs must appear only for the rendered stage.

    Spec Design 1: "Stage-specific basic-ingest rule names are rendered for
    the running stage only, not all three."
    """

    def test_staging_policy_has_no_dev_or_prod_ingest_rules(self):
        """render_device_policy('staging') must not reference dev or prod ingest rules."""
        _require_module()
        doc = render_device_policy("staging")
        doc_str = json.dumps(doc)
        assert "cms_dev_" not in doc_str, (
            "Staging policy contains dev-stage basic-ingest rule names."
        )
        assert "cms_prod_" not in doc_str, (
            "Staging policy contains prod-stage basic-ingest rule names."
        )
        # Anti-vacuity: staging's own rules must appear
        assert "cms_staging_" in doc_str, (
            "Staging policy contains no staging basic-ingest rule names at all. "
            "The stage argument is not being used."
        )

    def test_dev_policy_has_no_staging_or_prod_ingest_rules(self):
        """render_device_policy('dev') must not reference staging or prod ingest rules."""
        _require_module()
        doc = render_device_policy("dev")
        doc_str = json.dumps(doc)
        assert "cms_staging_" not in doc_str, (
            "Dev policy contains staging basic-ingest rule names."
        )
        assert "cms_prod_" not in doc_str, (
            "Dev policy contains prod basic-ingest rule names."
        )
        # S7 anti-vacuity: dev's own rules must appear
        assert "cms_dev_" in doc_str, (
            "Dev policy contains no dev-stage basic-ingest rule names at all. "
            "The stage argument is not being used for dev."
        )

    def test_prod_policy_has_no_dev_or_staging_ingest_rules(self):
        """render_device_policy('prod') must not reference dev or staging ingest rules."""
        _require_module()
        doc = render_device_policy("prod")
        doc_str = json.dumps(doc)
        assert "cms_dev_" not in doc_str, (
            "Prod policy contains dev basic-ingest rule names."
        )
        assert "cms_staging_" not in doc_str, (
            "Prod policy contains staging basic-ingest rule names."
        )
        # S7 anti-vacuity: prod's own rules must appear
        assert "cms_prod_" in doc_str, (
            "Prod policy contains no prod-stage basic-ingest rule names at all. "
            "The stage argument is not being used for prod."
        )


# ── TestModuleConstants ────────────────────────────────────────────────────────

class TestModuleConstants:
    """Module-level constants must export the canonical policy names (spec Design 1)."""

    def test_scoped_policy_name_constant(self):
        """SCOPED_POLICY_NAME == 'CMS-Vehicle-IoT-Policy-Scoped'."""
        _require_module()
        assert SCOPED_POLICY_NAME == "CMS-Vehicle-IoT-Policy-Scoped", (
            f"Expected SCOPED_POLICY_NAME='CMS-Vehicle-IoT-Policy-Scoped', "
            f"got {SCOPED_POLICY_NAME!r}."
        )

    def test_legacy_policy_name_constant(self):
        """LEGACY_POLICY_NAME == 'CMS-Vehicle-IoT-Policy'."""
        _require_module()
        assert LEGACY_POLICY_NAME == "CMS-Vehicle-IoT-Policy", (
            f"Expected LEGACY_POLICY_NAME='CMS-Vehicle-IoT-Policy', "
            f"got {LEGACY_POLICY_NAME!r}."
        )


# ── TestPolicySizeHelper ───────────────────────────────────────────────────────

class TestPolicySizeHelper:
    """``policy_size()`` must count non-whitespace characters exactly as AWS IoT does."""

    def test_counts_only_non_whitespace_chars(self):
        """policy_size({'a': 1}) == len(compact JSON) with no spaces."""
        _require_module()
        sample = {"a": 1}
        expected = len(json.dumps(sample, separators=(",", ":")))
        got = policy_size(sample)
        assert got == expected, (
            f"policy_size({sample!r}) returned {got}, expected {expected}. "
            f"The helper must count characters excluding all whitespace, "
            f"matching AWS IoT's quota measurement."
        )

    def test_pretty_and_compact_give_same_count(self):
        """Formatting whitespace must not inflate the count."""
        _require_module()
        doc = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow"}]}
        compact = json.dumps(doc, separators=(",", ":"))
        expected = sum(1 for c in compact if not c.isspace())
        assert policy_size(doc) == expected, (
            f"policy_size returned {policy_size(doc)}, expected {expected} "
            f"non-whitespace chars."
        )


# ── TestMutantRejection ────────────────────────────────────────────────────────

class TestMutantRejection:
    """Verify that the local evaluator catches the three mutants from review Cycle 1.

    These tests use the hardcoded ``_BASE_POLICY`` (inventory.md § 5) and do NOT
    call ``render_device_policy`` — they are ALWAYS GREEN, even before the module
    is implemented.  They demonstrate that the new tests added above would actually
    catch the mutations if they appeared in the rendered policy.

    Mutants reviewed:
      1. ``{"Action": ["iot:*"], "Resource": ["*"]}`` — passes original 14 tests
         because ``iot:*`` matched none of the literal action strings.
      2. ``{"Action": "iot:Publish", "Resource": ["arn:.../topic/*"]}`` (string
         Action) — passes original 14 tests because ``set("iot:Publish")`` gives
         characters, not ``{"iot:Publish"}``.
      3. An extra statement with ``NotResource`` — passes original 14 tests
         because ``stmt.get("Resource", [])`` returns ``[]``.
    """

    def test_base_policy_passes_structure_validation(self):
        """Sanity check: the § 5 reference policy is structurally valid."""
        validate_document_structure(_BASE_POLICY)  # must not raise

    def test_base_policy_has_no_scoping_violations(self):
        """Sanity check: every Pub/Sub/Recv resource in § 5 is thing-scoped."""
        violations = check_pub_recv_sub_scoping(_BASE_POLICY)
        assert not violations, (
            f"Unexpected scoping violations in _BASE_POLICY: {violations}"
        )

    def test_base_policy_has_no_boundary_violations(self):
        """Sanity check: no policy variable in § 5 has a forbidden right-hand suffix."""
        violations = check_right_hand_boundary(_BASE_POLICY)
        assert not violations, (
            f"Unexpected boundary violations in _BASE_POLICY: {violations}"
        )

    def test_mutant_iot_star_action_caught_by_validator(self):
        """Mutant 1: ``{"Action": ["iot:*"], "Resource": ["*"]}`` must be caught.

        Review Cycle 1: this extra statement passed all 14 original tests because
        the scoping filter ``actions & scoped_actions`` found no intersection
        (``iot:*`` is not in ``{"iot:Publish", "iot:Receive", "iot:Subscribe"}``).
        ``validate_document_structure`` rejects ``iot:*`` as not one of the four
        concrete IoT actions — it is a policy shorthand, not a service permission.
        ``test_all_actions_in_allowed_set`` catches this mutant in the rendered policy.
        """
        mutant = copy.deepcopy(_BASE_POLICY)
        mutant["Statement"].append({
            "Effect": "Allow",
            "Action": ["iot:*"],
            "Resource": ["*"],
        })
        with pytest.raises(PolicyEvalError, match=r"iot:\*"):
            validate_document_structure(mutant)

    def test_mutant_string_action_overbroad_resource_caught_by_scoping_check(self):
        """Mutant 2: string ``"Action": "iot:Publish"`` on ``"Resource": ["topic/*"]``.

        Review Cycle 1: this passed all 14 original tests because
        ``set(stmt.get("Action", []))`` on a bare string gives individual
        characters (``{'i','o','t',':','P',...}``), none of which are in
        ``{"iot:Publish", "iot:Receive", "iot:Subscribe"}``, so the loop body
        was never reached.  ``check_pub_recv_sub_scoping`` uses ``normalise_list``
        so the string is correctly converted to ``["iot:Publish"]`` before
        filtering.  ``test_all_pub_recv_sub_resources_scoped_to_vehicle`` (after
        the C1 fix) catches this mutant in the rendered policy.
        """
        mutant = copy.deepcopy(_BASE_POLICY)
        mutant["Statement"].append({
            "Effect": "Allow",
            "Action": "iot:Publish",        # bare string, not a list
            "Resource": ["arn:aws:iot:*:*:topic/*"],
        })
        violations = check_pub_recv_sub_scoping(mutant)
        assert violations, (
            "Expected check_pub_recv_sub_scoping to detect 'arn:aws:iot:*:*:topic/*' "
            "from a string-Action statement, but no violation was reported. "
            "The scoping check must use normalise_list() so bare-string Action fields "
            "are converted to ['iot:Publish'] rather than a set of characters."
        )
        found_resources = [r for _, r in violations]
        assert "arn:aws:iot:*:*:topic/*" in found_resources, (
            f"Expected 'arn:aws:iot:*:*:topic/*' in violations but got: {violations}"
        )

    def test_mutant_not_resource_caught_by_validator(self):
        """Mutant 3: a statement with ``NotResource`` must be caught.

        Review Cycle 1: an extra statement ``{"Action": ["iot:Publish"],
        "NotResource": ["arn:aws:iot:*:*:topic/cms/*"]}`` passed all 14 original
        tests because ``stmt.get("Resource", [])`` returns ``[]`` when the
        ``Resource`` key is absent — the scoping loop never ran.
        A ``NotResource`` statement authorizes the action on EVERY resource except
        those listed, giving every certificate full access minus the exclusions.
        ``validate_document_structure`` rejects the ``NotResource`` key.
        ``test_no_not_resource_statements`` catches this mutant in the rendered policy.
        """
        mutant = copy.deepcopy(_BASE_POLICY)
        mutant["Statement"].append({
            "Effect": "Allow",
            "Action": ["iot:Publish"],
            "NotResource": ["arn:aws:iot:*:*:topic/cms/*"],   # inverted resource
        })
        with pytest.raises(PolicyEvalError, match="NotResource"):
            validate_document_structure(mutant)

    def test_mutant_publish_condition_is_attached_false_caught_by_validator(self):
        """FG2.2 Mutant A: Publish statement with Condition IsAttached=false.

        Review Cycle 2 W10: this passed all 71 tests because ``evaluate`` returned
        ALLOW without reading ``Condition``, and ``validate_document_structure`` did
        not check Conditions at all.  A Publish Condition that requires
        ``IsAttached=false`` restricts the grant to the impossible case where the
        certificate is not attached — in practice the broker denies every publish,
        producing reason-code-135 on every FWE telemetry push.

        The fix: ``validate_document_structure`` now rejects any ``Condition`` on a
        non-Connect statement.  ``test_all_actions_in_allowed_set`` (parametrized
        over dev/staging/prod) catches this mutant in the rendered policy.
        """
        mutant = copy.deepcopy(_BASE_POLICY)
        # Add a Condition to the Publish statement (index 1 in _BASE_POLICY)
        for stmt in mutant["Statement"]:
            if normalise_list(stmt.get("Action", [])) == ["iot:Publish"]:
                stmt["Condition"] = {"Bool": {"iot:Connection.Thing.IsAttached": "false"}}
                break
        with pytest.raises(PolicyEvalError, match="Connect-only"):
            validate_document_structure(mutant)

    def test_mutant_subscribe_condition_client_id_caught_by_validator(self):
        """FG2.2 Mutant B: Subscribe statement with Condition on iot:ClientId.

        Review Cycle 2 W10: this passed all 71 tests for the same reason as
        Mutant A.  A Subscribe Condition ``StringEquals iot:ClientId "nobody"``
        refuses every subscriber that isn't the literal string "nobody" — in
        practice the broker denies every FWE collection_schemes subscription.
        ``validate_document_structure`` now rejects any ``Condition`` on a
        non-Connect statement, so this mutant is caught by
        ``test_all_actions_in_allowed_set`` (parametrized over all stages).
        """
        mutant = copy.deepcopy(_BASE_POLICY)
        for stmt in mutant["Statement"]:
            if normalise_list(stmt.get("Action", [])) == ["iot:Subscribe"]:
                stmt["Condition"] = {"StringEquals": {"iot:ClientId": "nobody"}}
                break
        with pytest.raises(PolicyEvalError, match="Connect-only"):
            validate_document_structure(mutant)

    def test_mutant_prod_only_overbroad_resource_caught_by_checks(self):
        """FG2.2 Mutant C: topic/cms/* added to a prod-like document.

        Review Cycle 2 Suggestion: this passed all 71 tests because no test
        rendered the prod document — the stage argument was always ``'staging'``.
        After FG2.2 parametrizes the structural and grant tests over dev/staging/
        prod, ``test_no_overbroad_wildcard_resources['prod']`` and
        ``test_all_pub_recv_sub_resources_scoped_to_vehicle['prod']`` both catch it.

        Demonstrated here using a prod-like variant of ``_BASE_POLICY``
        (``cms_staging_`` replaced with ``cms_prod_``) with ``topic/cms/*`` injected.
        ``check_pub_recv_sub_scoping`` catches it because ``topic/cms/*`` lacks both
        policy variables, so any vehicle's certificate can reach any ``cms/`` topic.
        """
        # Build a prod-like variant: replace staging rule names in the JSON round-trip
        mutant_str = json.dumps(_BASE_POLICY).replace("cms_staging_", "cms_prod_")
        mutant = json.loads(mutant_str)
        # Add the overbroad resource to the Publish statement
        for stmt in mutant["Statement"]:
            if "iot:Publish" in normalise_list(stmt.get("Action", [])):
                stmt["Resource"].append("arn:aws:iot:*:*:topic/cms/*")
                break
        # check_pub_recv_sub_scoping catches it: topic/cms/* has no vehicle variable
        violations = check_pub_recv_sub_scoping(mutant)
        assert violations, (
            "Expected check_pub_recv_sub_scoping to detect "
            "'arn:aws:iot:*:*:topic/cms/*' added to a prod-only policy. "
            "A parametrized prod test would catch this in the rendered policy."
        )
        found_resources = [r for _, r in violations]
        assert any("topic/cms/*" in r for r in found_resources), (
            f"Expected 'topic/cms/*' in violations, got: {violations}"
        )


# ── SDV OTA S10/S12 statements (T5.2c1) ───────────────────────────────────────

_OTA_STACK_PY = os.path.join(
    os.path.dirname(_HANDLER_DIR), "..", "..", "..", "..", "deployment", "stacks", "ota_stack.py"
)


def _cdk_role_alias_name():
    """``ota_stack.role_alias_name`` compiled from source, so this test needs no CDK import."""
    import ast

    with open(os.path.normpath(_OTA_STACK_PY)) as fh:
        tree = ast.parse(fh.read())
    fns = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "role_alias_name"]
    assert len(fns) == 1, "deployment/stacks/ota_stack.py must define role_alias_name(stage) once"
    ns: dict = {}
    exec(compile(ast.Module(body=fns, type_ignores=[]), _OTA_STACK_PY, "exec"), ns)  # noqa: S102
    return ns["role_alias_name"]


def _cdk_fn(stack_file: str, name: str):
    """A plain function from ``deployment/stacks/<stack_file>`` compiled from source (no CDK import)."""
    import ast

    path = os.path.normpath(os.path.join(os.path.dirname(_OTA_STACK_PY), stack_file))
    with open(path) as fh:
        tree = ast.parse(fh.read())
    fns = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name]
    assert len(fns) == 1, f"deployment/stacks/{stack_file} must define {name}() once"
    ns: dict = {}
    exec(compile(ast.Module(body=fns, type_ignores=[]), path, "exec"), ns)  # noqa: S102
    return ns[name]


class TestOtaStatements:
    """S10 (certificate-to-credentials alias) and S12 (cars never publish offers)."""

    @pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
    def test_role_alias_name_agrees_with_ota_stack(self, stage):
        _require_module()
        from iot_device_policy import ota_role_alias_name

        assert ota_role_alias_name(stage) == _cdk_role_alias_name()(stage)
        alias_stmts = [
            s for s in render_device_policy(stage)["Statement"]
            if "iot:AssumeRoleWithCertificate" in normalise_list(s.get("Action", []))
        ]
        assert [normalise_list(s["Resource"]) for s in alias_stmts] == [
            [f"arn:aws:iot:*:*:rolealias/{_cdk_role_alias_name()(stage)}",
             f"arn:aws:iot:*:*:rolealias/{_cdk_fn('campaign_scripts.py', 'role_alias_name')(stage)}"]
        ]

    @pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
    def test_campaign_scripts_alias_agrees_with_stack(self, stage):
        """p481 D6: the car may assume exactly the two aliases, and the scripts one matches the CDK name."""
        _require_module()
        from iot_device_policy import campaign_scripts_role_alias_name

        assert campaign_scripts_role_alias_name(stage) == _cdk_fn("campaign_scripts.py", "role_alias_name")(stage)

    def test_staging_size_is_recorded(self):
        """1560 before S10/S12, which add 283; moving -sim/-sim-* to the sim policy took 128.
        Update the module docstring with this."""
        _require_module()
        doc = render_device_policy("staging")
        assert policy_size(doc) == len("".join(json.dumps(doc).split())) == 1779

    @pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
    def test_offer_deny_is_unconditioned_and_covers_own_offer_topic(self, stage):
        _require_module()
        denies = [s for s in render_device_policy(stage)["Statement"] if s.get("Effect") == "Deny"]
        assert len(denies) == 1
        deny = denies[0]
        assert "Condition" not in deny and "NotResource" not in deny and "NotAction" not in deny
        assert normalise_list(deny["Action"]) == ["iot:Publish"]
        assert normalise_list(deny["Resource"]) == [
            "arn:aws:iot:*:*:topic/cms/fleetwise/vehicles/${iot:Connection.Thing.ThingName}/ota/offer"
        ]


# ── Evaluator rules for Deny and AssumeRoleWithCertificate (T5.2c1b) ──────────

_EV_THING_TOPIC = "arn:aws:iot:*:*:topic/cms/fleetwise/vehicles/${iot:Connection.Thing.ThingName}/"
_EV_ALIAS = "arn:aws:iot:*:*:rolealias/cms-test-ota-artifacts-reader"


def _ev_doc(*statements):
    return {"Version": "2012-10-17", "Statement": list(statements)}


_EV_ALLOW_ALL_OWN = {"Effect": "Allow", "Action": ["iot:Publish"], "Resource": [_EV_THING_TOPIC + "*"]}
_EV_DENY_OFFER = {"Effect": "Deny", "Action": ["iot:Publish"], "Resource": [_EV_THING_TOPIC + "ota/offer"]}


class TestEvaluatorDenyAndRoleAlias:
    """iot_policy_eval: Deny-wins, conditioned Deny refused, alias action scoped to rolealias/."""

    @pytest.mark.parametrize("order", ["allow-first", "deny-first"])
    def test_deny_overrides_allow_in_either_order(self, order):
        stmts = [_EV_ALLOW_ALL_OWN, _EV_DENY_OFFER]
        doc = _ev_doc(*(stmts if order == "allow-first" else stmts[::-1]))
        offer = _topic(f"cms/fleetwise/vehicles/{_THING_A}/ota/offer")
        status = _topic(f"cms/fleetwise/vehicles/{_THING_A}/ota/status")
        assert evaluate(doc, "iot:Publish", offer, _THING_A, _VID_A) == "DENY"
        assert evaluate(doc, "iot:Publish", status, _THING_A, _VID_A) == "ALLOW"

    def test_deny_alone_never_allows(self):
        doc = _ev_doc(_EV_DENY_OFFER)
        status = _topic(f"cms/fleetwise/vehicles/{_THING_A}/ota/status")
        assert evaluate(doc, "iot:Publish", status, _THING_A, _VID_A) == "DENY"

    def test_conditioned_deny_is_refused(self):
        deny = dict(_EV_DENY_OFFER, Condition={"Bool": {"iot:Connection.Thing.IsAttached": "true"}})
        with pytest.raises(PolicyEvalError, match="Deny with a 'Condition'"):
            validate_document_structure(_ev_doc(_EV_ALLOW_ALL_OWN, deny))

    def test_conditioned_connect_deny_is_refused(self):
        """The Connect IsAttached=true form is permitted on an Allow only; on a
        Deny it would slip past the Connect-only Condition rule."""
        deny = {
            "Effect": "Deny",
            "Action": ["iot:Connect"],
            "Resource": ["arn:aws:iot:*:*:client/${iot:Connection.Thing.ThingName}"],
            "Condition": {"Bool": {"iot:Connection.Thing.IsAttached": "true"}},
        }
        with pytest.raises(PolicyEvalError):
            validate_document_structure(_ev_doc(deny))

    @pytest.mark.parametrize("key", ["NotAction", "NotResource"])
    def test_deny_with_not_keys_is_refused(self, key):
        deny = dict(_EV_DENY_OFFER, **{key: ["iot:Publish"]})
        with pytest.raises(PolicyEvalError, match=key):
            validate_document_structure(_ev_doc(deny))

    def test_unknown_effect_is_refused(self):
        with pytest.raises(PolicyEvalError, match="Effect"):
            validate_document_structure(_ev_doc(dict(_EV_DENY_OFFER, Effect="Audit")))

    def test_assume_role_accepted_on_rolealias(self):
        stmt = {"Effect": "Allow", "Action": ["iot:AssumeRoleWithCertificate"], "Resource": [_EV_ALIAS]}
        validate_document_structure(_ev_doc(stmt))

    @pytest.mark.parametrize(
        "resource",
        [
            _EV_THING_TOPIC + "ota/offer",
            "arn:aws:iot:*:*:client/${iot:Connection.Thing.ThingName}",
            "*",
        ],
        ids=["topic", "client", "star"],
    )
    def test_assume_role_refused_off_rolealias(self, resource):
        stmt = {"Effect": "Allow", "Action": ["iot:AssumeRoleWithCertificate"], "Resource": [_EV_ALIAS, resource]}
        with pytest.raises(PolicyEvalError, match="only on 'rolealias/' resources"):
            validate_document_structure(_ev_doc(stmt))

    @pytest.mark.parametrize("action", sorted(ALL_IOT_ACTIONS))
    def test_rolealias_refused_for_other_actions(self, action):
        stmt = {"Effect": "Allow", "Action": [action], "Resource": [_EV_ALIAS]}
        with pytest.raises(PolicyEvalError, match="accepted only for"):
            validate_document_structure(_ev_doc(stmt))

    def test_assume_role_must_be_sole_action(self):
        stmt = {"Effect": "Allow", "Action": ["iot:AssumeRoleWithCertificate", "iot:Publish"], "Resource": [_EV_ALIAS]}
        with pytest.raises(PolicyEvalError, match="only action"):
            validate_document_structure(_ev_doc(stmt))
