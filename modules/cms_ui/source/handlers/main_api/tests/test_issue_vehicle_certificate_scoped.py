# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Failing test skeletons for the scoped-provisioning interface — spec T1.3 (red phase).

Tests cover the provisioning changes described in spec § Design 2 and the
single-source-of-truth requirement in spec § Design 1:

  - ``_issue_vehicle_certificate`` calls ``attach_thing_principal`` with
    ``thingPrincipalType="EXCLUSIVE_THING"`` (currently absent → FAIL)
  - ``_issue_vehicle_certificate`` sets the ``vehicleId`` attribute on the
    IoT Thing (currently absent → FAIL)
  - ``_issue_vehicle_certificate`` attaches ``CMS-Vehicle-IoT-Policy-Scoped``,
    never ``CMS-Vehicle-IoT-Policy`` (current code uses legacy name → FAIL)
  - ``backfill_veh_vo_001_cert.py`` does not carry a hand-maintained copy of
    the policy document (currently it does → FAIL)
  - ``backfill_veh_vo_001_cert.py`` imports ``render_device_policy`` from
    ``iot_device_policy`` (currently it does not → FAIL)

Changes from FG1.3b (addresses review.md Cycle 1: C2, W6, W7, Suggestion 9):

  C2 — ``IotCallCapture._tracked`` now records kwargs AFTER the call returns,
       so a call that raises (Stubber mismatch, ParamValidationError, etc.)
       does NOT appear in ``capture.recorded``.  Every provisioning test also
       asserts ``vehicle_item["hasCertificate"] is True`` and calls
       ``stubber.assert_no_pending_responses()``, so a swallowed exception is
       caught immediately.

  W6 — Two new tests cover previously-untested spec paths:
       ``test_legacy_policy_name_never_used_on_drift_branch``: exercises the
       ResourceAlreadyExistsException path for create_policy and asserts that
       create_policy_version and attach_principal_policy both use the scoped
       name, never the legacy one.
       ``test_existing_thing_sets_vehicle_id_attribute_via_update_thing``:
       exercises the path where create_thing raises AlreadyExists and asserts
       that update_thing is then called with the vehicleId attribute.

  W7 — Two new ``TestBackfillParity`` tests run the backfill's
       ``_ensure_shared_policy`` and ``_issue_certificate`` against real
       Stubber-backed clients and compare ``policyDocument`` by value against
       ``render_device_policy(stage)`` (fails until iot_device_policy.py exists).

  Suggestion 9 — ``test_stubber_validates_kwargs_not_positional`` now makes
                 one invalid call against a real boto3 client and asserts
                 ``ParamValidationError``, proving Stubber (not MagicMock) is
                 in use and that recording-after-call is load-bearing.

Changes from Fix Group S1.1 (addresses security-review.md Cycle 1: W1, Suggestion 6):

  W1 — ``vehicleId`` uniqueness is not enforced at Lambda provisioning time.
       New class ``TestVehicleIdUniqueness`` adds three failing tests:
       ``test_pre_mint_duplicate_refuses_enrollment``: Stubber returns another
       thing with the same vehicleId before minting; expects
       ``hasCertificate=False``, ``certificateError`` set, and
       ``create_keys_and_certificate`` never called.
       ``test_post_write_duplicate_removes_attribute_and_refuses``: Stubber
       returns two things after the attribute write; expects the attribute
       removal ``update_thing`` call and ``hasCertificate=False``.
       ``test_paginated_list_things_followed_to_end``: page 1 of
       ``list_things`` returns no duplicate but carries ``nextToken``; page 2
       returns the duplicate; expects the function to follow pagination and
       refuse.

  All three existing Stubber flows (``_make_stubber``,
  ``_make_existing_thing_stubber``, ``_make_drift_branch_stubber``) now
  queue the pre-mint and post-write ``list_things`` calls in the order
  spec § Design 2 gives.  With the current ``index.py`` (no ``list_things``
  calls) the Stubber receives ``create_keys_and_certificate`` first and
  raises ``StubResponseError``, making ``hasCertificate=False``; the
  ``_assert_provisioning_correct`` assertion ``hasCertificate is True``
  therefore fails → all three TestProvisioningDocument tests are red.

  Suggestion 6 — ``_assert_provisioning_correct`` assertion 2 now uses
                 ``principal_types == ["EXCLUSIVE_THING"]`` (exact list
                 equality), not ``"EXCLUSIVE_THING" in principal_types``.
                 An implementation that calls ``attach_thing_principal``
                 twice — once with EXCLUSIVE and once with NON_EXCLUSIVE —
                 would pass the old assertion but fails the new one.

  ``_assert_provisioning_correct`` gains assertion 1.5 (after the
  ``hasCertificate`` check, before the EXCLUSIVE_THING check): asserts that
  ``list_things`` was called at least twice with exact kwargs
  ``attributeName="vehicleId"`` and ``attributeValue=_VEHICLE_ID``, and
  that no call passed ``usePrefixAttributeValue=True``.

Changes from FG2.1 (addresses review.md Cycle 2: C3, W8, backfill suggestions):

  W8 — All IoT clients are now created via ``botocore.session`` directly
       (``_make_iot_client()``), not through ``boto3``.  ``test_connected_-
       services_routes.py`` and ``test_dispatch_stamp.py`` both call
       ``sys.modules.setdefault('boto3', <MagicMock>)`` and pytest collects
       them before this file, so the earlier ``import boto3 as _real_boto3``
       pattern received a MagicMock.  ``botocore`` is not touched by those
       stubs, so ``_bcore_session.get_session().create_client(...)`` always
       returns a real client regardless of import order.

  C3 — ``_assert_provisioning_correct`` helper asserts all six provisioning
       properties (hasCertificate, EXCLUSIVE_THING, vehicleId attribute, scoped
       name on every policy call, no legacy name, policyDocument equality) in
       one place.  ``TestProvisioningDocument`` runs the helper over all three
       Stubber flows (new thing, existing thing, drift), so the four C3 mutants
       are each caught:

         Mutant 1 — broad document under the scoped name → fails policyDocument check
         Mutant 2 — legacy name on the existing-thing branch → fails scoped-name check
         Mutant 3 — NON_EXCLUSIVE_THING → fails EXCLUSIVE_THING check
         Mutant 4 — no policy attached on existing-thing branch → fails attach check

  Backfill suggestion — ``test_backfill_and_main_api_produce_identical_documents``
       was a tautology (compared render_device_policy with its own re-export).
       Replaced by the C3 helper's policyDocument check in TestProvisioningDocument.
       ``_ensure_shared_policy`` now receives ``stage`` explicitly; one test uses
       a stage other than ``staging`` to catch a backfill that ignores its stage
       argument.

``botocore.stub.Stubber`` is used for the IoT client as required by the task
constraint: boto3 IoT calls are keyword-only, and ``MagicMock`` accepts any
signature, masking parameter-name mistakes.

``IotCallCapture`` wraps the Stubber-backed client to record every call's
kwargs for post-call assertions.  The Stubber provides permissive responses
(no ``expected_params``) so the function runs to completion; the assertions
then check that the RECORDED kwargs match the new spec.

Run::

    cd modules/cms_ui/source/handlers/main_api
    python3 -m pytest tests/test_issue_vehicle_certificate_scoped.py -v
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from collections import defaultdict
from unittest import mock

# ── Path bootstrap ────────────────────────────────────────────────────────────
# tests/ → main_api/ (handler directory)
_HANDLER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _HANDLER_DIR)

# ── Repo root ─────────────────────────────────────────────────────────────────
# Used to locate deployment/scripts/provision_vehicle_certificate.py for the
# single-source-of-truth parity test (TestOperatorPathParity).
def _find_repo_root() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    for _ in range(10):
        if os.path.isfile(os.path.join(here, "deployment", "stacks", "ui_stack.py")):
            return here
        parent = os.path.dirname(here)
        if parent == here:
            break
        here = parent
    raise AssertionError(
        "Could not locate the repo root (no deployment/stacks/ui_stack.py found). "
        "The operator-path parity test cannot run."
    )


_REPO_ROOT = _find_repo_root()
_OPERATOR_CLI_PATH = os.path.join(
    _REPO_ROOT, "deployment", "scripts", "provision_vehicle_certificate.py"
)

# ── Real IoT client via botocore (W8 fix) ─────────────────────────────────────
# W8: ``test_connected_services_routes.py`` and ``test_dispatch_stamp.py`` both
# call ``sys.modules.setdefault('boto3', <MagicMock>)`` and pytest collects them
# before this file (alphabetical order).  The earlier ``import boto3 as
# _real_boto3`` therefore received the MagicMock, making ``_real_boto3.client(...)``
# return a MagicMock instead of a real IoT client, which broke the Stubber.
#
# Fix: use ``botocore.session`` directly.  ``botocore`` is not replaced by any
# other test module, so ``_bcore_session.get_session().create_client(...)``
# always returns a real botocore client regardless of import order.
import botocore.session as _bcore_session  # noqa: E402
from botocore.exceptions import ParamValidationError  # noqa: E402
from botocore.stub import Stubber  # noqa: E402

# ── Stub boto3 + local deps so index.py imports cleanly ──────────────────────
# index.py makes module-level boto3 calls (boto3.resource, boto3.client) and
# imports several local helpers.  Stub them to prevent accidental AWS calls
# during import.
_boto3_stub = mock.MagicMock()
_boto3_stub.resource = mock.MagicMock(return_value=mock.MagicMock())
_boto3_stub.client = mock.MagicMock(return_value=mock.MagicMock())
sys.modules["boto3"] = _boto3_stub  # replaces for subsequent `import boto3` calls

_cache_stub = mock.MagicMock()
_cache_stub.create_cached_dynamodb_client = mock.MagicMock(return_value=mock.MagicMock())
sys.modules.setdefault("cache_client", _cache_stub)

_event_stub = mock.MagicMock()
_event_stub.enrich_event_with_catalog = mock.MagicMock()
_event_stub.normalize_event_response = mock.MagicMock()
sys.modules.setdefault("event_catalog_helper", _event_stub)

# Required env vars so index.py module-level code does not raise
os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("REDIS_ENDPOINT", "")
os.environ.setdefault("VEHICLES_TABLE_NAME", "test-vehicles")
os.environ.setdefault("FLEETS_TABLE_NAME", "test-fleets")
os.environ.setdefault("DASHBOARD_METRICS_CACHE_TABLE", "test-cache")
os.environ.setdefault("MODEL_MANIFEST_TABLE_NAME", "test-model-manifest")
os.environ.setdefault("VEHICLE_CERTIFICATES_TABLE_NAME", "test-vehicle-certificates")
os.environ.setdefault("CAMPAIGNS_TABLE_NAME", "test-campaigns")

import pytest  # noqa: E402

import index  # noqa: E402  (index is in _HANDLER_DIR, already on sys.path)

# ── IotCallCapture ────────────────────────────────────────────────────────────

class IotCallCapture:
    """Wraps a Stubber-backed boto3 IoT client to record every call's kwargs.

    The Stubber enforces that called methods are valid IoT operations and
    supplies canned responses.  ``IotCallCapture`` adds a recording layer so
    tests can assert on exactly which kwargs were passed to each operation.

    **C2 fix**: kwargs are recorded AFTER the call returns successfully.
    If the underlying call raises (Stubber mismatch, ParamValidationError,
    ClientError, etc.) the kwargs are NOT recorded.  This means a test that
    checks ``capture.recorded`` is not fooled by calls that raised before the
    Stubber consumed the response — an exception that reaches the outer
    try/except in ``_issue_vehicle_certificate`` will leave
    ``vehicle_item["hasCertificate"] = False``, which the post-call assertion
    in each test catches.

    ``exceptions`` is exposed as a property (not routed through ``__getattr__``)
    so that ``except iot_client.exceptions.ResourceAlreadyExistsException`` in
    the function under test resolves correctly.
    """

    def __init__(self, client) -> None:
        self._client = client
        self.recorded: dict[str, list[dict]] = defaultdict(list)
        #: Successful calls in call order, as (operation, kwargs).
        self.sequence: list[tuple[str, dict]] = []

    @property
    def exceptions(self):
        return self._client.exceptions

    def __getattr__(self, name: str):
        attr = getattr(self._client, name)
        if callable(attr):
            def _tracked(**kwargs):
                # C2 fix: make the call FIRST; only record if it succeeds.
                # A call that raises (bad params, Stubber mismatch, ClientError)
                # propagates the exception without adding a phantom entry to
                # self.recorded.
                result = attr(**kwargs)
                self.recorded[name].append(kwargs)
                self.sequence.append((name, kwargs))
                return result
            return _tracked
        return attr


# ── Helpers ───────────────────────────────────────────────────────────────────

# certificateId shape: min=64, max=64, pattern=(0x)?[a-fA-F0-9]+
_CERT_ID = "a" * 64
_CERT_ARN = f"arn:aws:iot:us-east-1:123456789012:cert/{_CERT_ID}"
_VIN = "1MRDNTEST00000001"  # synthetic Meridian-style VIN, no real WMI
_VEHICLE_ID = "MRDN0000000000001"
_LEGACY_POLICY_NAME = "CMS-Vehicle-IoT-Policy"
# SDV OTA D4: the thing type is the vehicle row's modelManifestName.
_THING_TYPE = "MERIDIAN-AZIMUTH"
_THING_TYPE_RESPONSE = {
    "thingTypeName": _THING_TYPE,
    "thingTypeArn": f"arn:aws:iot:us-east-1:123456789012:thingtype/{_THING_TYPE}",
    "thingTypeId": "tt-0001",
}
_THING_TYPE_DESCRIBE = {
    **_THING_TYPE_RESPONSE,
    "thingTypeProperties": {"searchableAttributes": ["vehicleId"]},
    "thingTypeMetadata": {"deprecated": False},
}
_SCOPED_POLICY_NAME = "CMS-Vehicle-IoT-Policy-Scoped"
_SIM_POLICY_NAME = "CMS-Vehicle-IoT-Policy-Sim"


def _add_sim_policy_responses(stubber):
    """Queue the sim-policy create + attach that follow the scoped attach.

    main_api stores the key, so it ensures and attaches CMS-Vehicle-IoT-Policy-Sim
    (issue 2026-12-17-device-policy-sim-client-ids-any-cert).
    """
    stubber.add_response(
        "create_policy",
        {
            "policyName": _SIM_POLICY_NAME,
            "policyArn": f"arn:aws:iot:us-east-1:123456789012:policy/{_SIM_POLICY_NAME}",
            "policyDocument": "{}",
            "policyVersionId": "1",
        },
    )
    stubber.add_response("attach_principal_policy", {})


def _make_iot_client():
    """Return a real botocore IoT client.

    W8 fix: uses ``botocore.session`` directly instead of ``boto3``, so the
    client is always real regardless of what other test modules have placed in
    ``sys.modules['boto3']``.
    """
    return _bcore_session.get_session().create_client("iot", region_name="us-east-1")


def _make_stubber():
    """Return (client, stubber, capture) with permissive responses for the happy-path.

    'Permissive' means no ``expected_params`` on most responses, so the function
    runs to completion regardless of exact kwargs.  Assertions then inspect
    ``capture.recorded`` for the new behaviour.

    S1.1 (spec § Design 2 uniqueness): two ``list_things`` calls are now queued:
      - slot 1 (pre-mint check): returns an empty list → no duplicate, proceed.
      - slot 4 (post-write re-check, after ``create_thing``): returns only this
        VIN → no duplicate, proceed.

    With the current ``index.py`` (no ``list_things`` calls) the Stubber pops
    the pre-mint response for the first real call (``create_keys_and_certificate``)
    and raises ``StubResponseError`` (operation mismatch), making
    ``hasCertificate=False``.  The ``hasCertificate is True`` assertion in
    ``_assert_provisioning_correct`` then fails → test is red.
    """
    iot = _make_iot_client()
    stubber = Stubber(iot)

    # 1. list_things (pre-mint uniqueness check) — empty → no duplicate (S1.1)
    stubber.add_response("list_things", {"things": []})
    # 2. create_keys_and_certificate — response fields used by the function
    stubber.add_response(
        "create_keys_and_certificate",
        {
            "certificateId": _CERT_ID,
            "certificateArn": _CERT_ARN,
            "certificatePem": "-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----",
            "keyPair": {"PublicKey": "PUBKEY", "PrivateKey": "PRIVKEY"},
        },
    )
    # 3. create_thing — accepts any kwargs (permissive: no expected_params)
    stubber.add_response("create_thing_type", _THING_TYPE_RESPONSE)  # SDV OTA D4
    stubber.add_response("describe_thing_type", _THING_TYPE_DESCRIBE)
    stubber.add_response("create_thing", {})
    # 4. list_things (post-write re-check) — only this VIN → no conflict (S1.1)
    stubber.add_response("list_things", {"things": [{"thingName": _VIN}]})
    # 5. create_policy — accept any kwargs; first call succeeds
    stubber.add_response(
        "create_policy",
        {
            "policyName": _SCOPED_POLICY_NAME,
            "policyArn": f"arn:aws:iot:us-east-1:123456789012:policy/{_SCOPED_POLICY_NAME}",
            "policyDocument": "{}",
            "policyVersionId": "1",
        },
    )
    # 6. attach_thing_principal — permissive
    stubber.add_response("attach_thing_principal", {})
    # 7. attach_principal_policy — permissive
    stubber.add_response("attach_principal_policy", {})
    _add_sim_policy_responses(stubber)

    stubber.activate()
    capture = IotCallCapture(iot)
    return iot, stubber, capture


def _make_drift_branch_stubber():
    """Return (client, stubber, capture) for the policy-drift branch.

    ``create_policy`` raises ``ResourceAlreadyExistsException``, then the code
    reads the live version, finds it differs, and calls ``create_policy_version``
    to republish.  The test asserts that neither ``create_policy_version`` nor
    ``attach_principal_policy`` uses the legacy policy name.

    S1.1 (spec § Design 2 uniqueness): two ``list_things`` calls are added:
      - slot 1 (pre-mint): empty → no duplicate.
      - slot 4 (post-write, after ``create_thing``): only this VIN → no conflict.

    Queue order (Stubber is positional):
      list_things (empty) → create_keys_and_certificate → create_thing →
      list_things (only _VIN) → create_policy (error) →
      get_policy → list_policy_versions → create_policy_version →
      attach_thing_principal → attach_principal_policy
    """
    iot = _make_iot_client()
    stubber = Stubber(iot)

    # 1. list_things (pre-mint check) — empty (S1.1)
    stubber.add_response("list_things", {"things": []})
    stubber.add_response(
        "create_keys_and_certificate",
        {
            "certificateId": _CERT_ID,
            "certificateArn": _CERT_ARN,
            "certificatePem": "-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----",
            "keyPair": {"PublicKey": "PUBKEY", "PrivateKey": "PRIVKEY"},
        },
    )
    stubber.add_response("create_thing_type", _THING_TYPE_RESPONSE)  # SDV OTA D4
    stubber.add_response("describe_thing_type", _THING_TYPE_DESCRIBE)
    stubber.add_response("create_thing", {})
    # post-write list_things (S1.1) — only this VIN
    stubber.add_response("list_things", {"things": [{"thingName": _VIN}]})
    # create_policy raises AlreadyExists — triggers the drift branch
    stubber.add_client_error(
        "create_policy",
        service_error_code="ResourceAlreadyExistsException",
        service_message="Policy already exists.",
    )
    # get_policy returns a document that DIFFERS from the current code's desired
    # doc, so the version-update path is taken (not the "already up-to-date" path).
    stubber.add_response(
        "get_policy",
        {
            "policyName": _SCOPED_POLICY_NAME,
            "policyArn": f"arn:aws:iot:us-east-1:123456789012:policy/{_SCOPED_POLICY_NAME}",
            "policyDocument": '{"Version":"old-differs"}',
            "defaultVersionId": "1",
        },
    )
    # list_policy_versions — empty list means no delete-loop; goes straight to
    # create_policy_version.
    stubber.add_response("list_policy_versions", {"policyVersions": []})
    stubber.add_response(
        "create_policy_version",
        {
            "policyArn": f"arn:aws:iot:us-east-1:123456789012:policy/{_SCOPED_POLICY_NAME}",
            "policyDocument": "{}",
            "policyVersionId": "2",
            "isDefaultVersion": True,
        },
    )
    stubber.add_response("attach_thing_principal", {})
    stubber.add_response("attach_principal_policy", {})
    _add_sim_policy_responses(stubber)

    stubber.activate()
    capture = IotCallCapture(iot)
    return iot, stubber, capture


def _make_existing_thing_stubber():
    """Return (client, stubber, capture) for the existing-thing path.

    ``create_thing`` raises ``ResourceAlreadyExistsException``.  The new code
    must call ``update_thing`` next to set the ``vehicleId`` attribute; the
    Stubber places ``update_thing`` immediately after the error so that the
    current code (which skips ``update_thing`` and calls ``create_policy``
    instead) receives a ``StubAssertionError`` on the ``create_policy`` call,
    which propagates through the re-raise in the policy block and is caught by
    the outer except, setting ``hasCertificate=False``.

    S1.1 (spec § Design 2 uniqueness): two ``list_things`` calls are added:
      - slot 1 (pre-mint): empty → no duplicate.
      - slot 5 (post-write, after ``update_thing``): only this VIN → no conflict.

    Queue order (Stubber is positional):
      list_things (empty) → create_keys_and_certificate → create_thing (error) →
      update_thing → list_things (only _VIN) → create_policy →
      attach_thing_principal → attach_principal_policy

    With the CURRENT code: create_thing error is caught; next call is
    create_policy, but the Stubber expects update_thing → StubAssertionError →
    re-raised → hasCertificate=False → test assertion fails.

    With the FIXED code: update_thing is called immediately after the error,
    all queue slots consumed in order → hasCertificate=True → test passes.
    """
    iot = _make_iot_client()
    stubber = Stubber(iot)

    # 1. list_things (pre-mint check) — empty (S1.1)
    stubber.add_response("list_things", {"things": []})
    stubber.add_response(
        "create_keys_and_certificate",
        {
            "certificateId": _CERT_ID,
            "certificateArn": _CERT_ARN,
            "certificatePem": "-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----",
            "keyPair": {"PublicKey": "PUBKEY", "PrivateKey": "PRIVKEY"},
        },
    )
    stubber.add_response("create_thing_type", _THING_TYPE_RESPONSE)  # SDV OTA D4
    stubber.add_response("describe_thing_type", _THING_TYPE_DESCRIBE)
    stubber.add_client_error(
        "create_thing",
        service_error_code="ResourceAlreadyExistsException",
        service_message="Thing already exists.",
    )
    # update_thing must be called BEFORE list_things and create_policy when the
    # thing exists.  Permissive (no expected_params) so kwargs are checked via
    # capture.recorded.
    stubber.add_response("update_thing", {})
    # 5. list_things (post-write re-check) — only this VIN (S1.1)
    stubber.add_response("list_things", {"things": [{"thingName": _VIN}]})
    stubber.add_response(
        "create_policy",
        {
            "policyName": _SCOPED_POLICY_NAME,
            "policyArn": f"arn:aws:iot:us-east-1:123456789012:policy/{_SCOPED_POLICY_NAME}",
            "policyDocument": "{}",
            "policyVersionId": "1",
        },
    )
    stubber.add_response("attach_thing_principal", {})
    stubber.add_response("attach_principal_policy", {})
    _add_sim_policy_responses(stubber)

    stubber.activate()
    capture = IotCallCapture(iot)
    return iot, stubber, capture


def _make_ddb_mock():
    """Return a MagicMock DynamoDB resource.  The function writes to a Table."""
    ddb = mock.MagicMock()
    ddb.Table.return_value.put_item.return_value = {}
    return ddb


def _call_issue_certificate(capture, ddb=None, stage="staging"):
    """Call _issue_vehicle_certificate with the capture client and return the mutated vehicle_item.

    ``DEPLOYMENT_STAGE`` is patched around the call itself (review Cycle 3 W11), so the
    stage the function renders is the one the assertions expect, whether the file runs
    alone (stage unset) or under ``pytest tests/`` (another module sets it to ``test``).
    """
    if ddb is None:
        ddb = _make_ddb_mock()
    vehicle_item = {"vin": _VIN, "vehicleId": _VEHICLE_ID, "modelManifestName": _THING_TYPE}
    with mock.patch.dict(
        os.environ,
        {
            "VEHICLE_CERTIFICATES_TABLE_NAME": "test-vehicle-certificates",
            "DEPLOYMENT_STAGE": stage,
        },
    ):
        index._issue_vehicle_certificate(
            iot_client=capture,
            dynamodb=ddb,
            vehicle_item=vehicle_item,
            model_manifest=None,
        )
    return vehicle_item


def _assert_provisioning_correct(vehicle_item, stubber, capture, stage="staging"):
    """C3 assertion helper: verify all provisioning properties over any Stubber flow.

    Asserts (review.md Cycle 2, C3; security-review.md Cycle 1 W1 + Suggestion 6):
      1. ``hasCertificate is True`` and no pending Stubber responses (function
         ran to completion without swallowing an exception).
      1.5. ``list_things`` was called at least twice (pre-mint + post-write) with
         ``attributeName="vehicleId"``, ``attributeValue=_VEHICLE_ID``, and
         ``usePrefixAttributeValue`` absent or False. (S1.1 W1)
      2. ``attach_thing_principal`` was called with
         ``thingPrincipalType="EXCLUSIVE_THING"`` and
         ``principal_types == ["EXCLUSIVE_THING"]`` (exact list equality). (S1.1 Suggestion 6)
      3. ``create_thing`` or ``update_thing`` set the ``vehicleId`` attribute
         to ``_VEHICLE_ID``.
      4. Every ``create_policy``, ``create_policy_version`` and
         ``attach_principal_policy`` call used the scoped name; the legacy name
         never appears.
      5. ``attach_principal_policy`` was called with the scoped name at least
         once (catches the "no policy attached" mutant).
      6. ``json.loads(policyDocument) == render_device_policy(stage)`` for every
         ``create_policy`` and ``create_policy_version`` call, with
         ``DEPLOYMENT_STAGE`` patched to ``stage`` (catches the "broad document
         under the scoped name" mutant).

    Which mutant each assertion catches:
      - Mutant 1 (broad document under scoped name) → assertion 6
      - Mutant 2 (legacy name on existing-thing branch) → assertion 4
      - Mutant 3 (NON_EXCLUSIVE_THING) → assertion 2
      - Mutant 4 (no policy attached) → assertion 5
      - S1.1 mut_no_premint / mut_no_postwrite → assertion 1.5
      - S1.1 mut_prefix_match → assertion 1.5 (usePrefixAttributeValue check)
    """
    # 1. Function ran to completion.
    assert vehicle_item.get("hasCertificate") is True, (
        "hasCertificate is not True — the function raised and swallowed an exception. "
        f"certificateError={vehicle_item.get('certificateError')!r}. "
        "Ensure all Stubber responses were consumed without raising. "
        "With S1.1 Stubbers, the pre-mint list_things is slot 1; a function "
        "that skips it receives StubResponseError on create_keys_and_certificate."
    )
    assert "certificateError" not in vehicle_item, (
        f"certificateError was set: {vehicle_item.get('certificateError')!r}"
    )
    stubber.assert_no_pending_responses()

    # 1.5. list_things called with exact-match kwargs (S1.1 W1 + Suggestion 6).
    lt_calls = capture.recorded.get("list_things", [])
    assert len(lt_calls) >= 2, (
        f"list_things was called {len(lt_calls)} time(s); expected at least 2 "
        "(one pre-mint check + one post-write re-check, spec § Design 2). "
        f"Recorded list_things calls: {lt_calls}. "
        "Implement vehicleId uniqueness enforcement (T2.1, spec § Design 2 W1)."
    )
    for i, lt in enumerate(lt_calls):
        assert lt.get("attributeName") == "vehicleId", (
            f"list_things call {i}: attributeName={lt.get('attributeName')!r}; "
            "expected 'vehicleId'. Uniqueness check must filter by attributeName."
        )
        assert lt.get("attributeValue") == _VEHICLE_ID, (
            f"list_things call {i}: attributeValue={lt.get('attributeValue')!r}; "
            f"expected {_VEHICLE_ID!r}. Exact-match required (spec § Design 2)."
        )
        assert lt.get("usePrefixAttributeValue") is not True, (
            f"list_things call {i}: usePrefixAttributeValue=True was passed; "
            "spec § Design 2 requires an exact-match check, not a prefix match. "
            "(security-review.md Cycle 1 Accept 5)"
        )

    # 2. EXCLUSIVE_THING in attach_thing_principal — exact list equality (S1.1 Suggestion 6).
    atp_calls = capture.recorded.get("attach_thing_principal", [])
    assert atp_calls, "attach_thing_principal was never called."
    for c in atp_calls:
        assert c.get("thingName") == _VIN and c.get("principal") == _CERT_ARN, (
            f"attach_thing_principal must bind this certificate to the VIN-named thing; "
            f"got thingName={c.get('thingName')!r}, principal={c.get('principal')!r}."
        )
    principal_types = [c.get("thingPrincipalType") for c in atp_calls]
    assert principal_types == ["EXCLUSIVE_THING"], (
        f"attach_thing_principal principal_types must be exactly ['EXCLUSIVE_THING']. "
        f"Got: {principal_types}. "
        "An implementation that calls attach_thing_principal twice (EXCLUSIVE then "
        "NON_EXCLUSIVE) would pass the old 'in' check but fails this exact check. "
        "(spec § Design 2; security-review.md Cycle 1 Suggestion 6)"
    )

    # 3. vehicleId attribute in create_thing or update_thing.
    all_thing_calls = (
        capture.recorded.get("create_thing", [])
        + capture.recorded.get("update_thing", [])
    )
    vehicle_id_set = any(
        c.get("attributePayload", {}).get("attributes", {}).get("vehicleId")
        == _VEHICLE_ID
        for c in all_thing_calls
    )
    assert vehicle_id_set, (
        f"Neither create_thing nor update_thing set "
        f"attributePayload.vehicleId={_VEHICLE_ID!r}. "
        f"Recorded thing calls: {all_thing_calls}. "
        "Implement thing attribute setting (spec § Design 2)."
    )

    # 4. Scoped name on every policy call; legacy name must never appear.
    for call_name in ("create_policy", "create_policy_version", "attach_principal_policy"):
        for call in capture.recorded.get(call_name, []):
            pn = call.get("policyName")
            assert pn != _LEGACY_POLICY_NAME, (
                f"{call_name} used legacy policyName={pn!r}. "
                f"Spec Constraint: never write into {_LEGACY_POLICY_NAME!r}. "
                "Fix T2.1."
            )
            if call_name in ("create_policy", "create_policy_version"):
                assert pn in (_SCOPED_POLICY_NAME, _SIM_POLICY_NAME), (
                    f"{call_name} used policyName={pn!r}; "
                    f"expected {_SCOPED_POLICY_NAME!r} or {_SIM_POLICY_NAME!r}. Fix T2.1."
                )

    # 5. attach_principal_policy must have been called with the scoped name
    #    (catches the "no policy attached" mutant).
    app_calls = capture.recorded.get("attach_principal_policy", [])
    app_policy_names = [c.get("policyName") for c in app_calls]
    assert _SCOPED_POLICY_NAME in app_policy_names, (
        f"attach_principal_policy was never called with "
        f"policyName={_SCOPED_POLICY_NAME!r}. "
        f"Got: {app_policy_names}. "
        "The scoped policy must be attached on every enrollment (spec § Design 2)."
    )
    # 5.5. main_api stores the key, so it attaches exactly both CMS device
    #      policies, to this certificate (issue 2026-12-17-device-policy-sim-client-ids-any-cert).
    assert app_policy_names == [_SCOPED_POLICY_NAME, _SIM_POLICY_NAME], app_policy_names
    assert {c.get("principal") for c in app_calls} == {_CERT_ARN}, app_calls

    # 6. policyDocument == render_device_policy(stage) for create_policy and
    #    create_policy_version (catches the "broad document under scoped name" mutant).
    iot_policy_path = os.path.join(_HANDLER_DIR, "iot_device_policy.py")
    if not os.path.isfile(iot_policy_path):
        pytest.fail(
            f"iot_device_policy.py not found at {iot_policy_path}. "
            "Implement it (Group 2 T2.1) to verify policyDocument equality. "
            "This is the single-source-of-truth requirement (spec § Design 1)."
        )
    _ispec = importlib.util.spec_from_file_location("_iot_pol_assert_helper", iot_policy_path)
    _imod = importlib.util.module_from_spec(_ispec)
    _ispec.loader.exec_module(_imod)  # type: ignore[union-attr]
    with mock.patch.dict(os.environ, {"DEPLOYMENT_STAGE": stage}):
        expected_docs = {
            _SCOPED_POLICY_NAME: _imod.render_device_policy(stage),
            _SIM_POLICY_NAME: _imod.render_sim_policy(stage),
        }

    for call_name in ("create_policy", "create_policy_version"):
        for call in capture.recorded.get(call_name, []):
            expected_doc = expected_docs[call.get("policyName")]
            raw = call.get("policyDocument", "{}")
            try:
                actual_doc = json.loads(raw)
            except json.JSONDecodeError as exc:
                pytest.fail(
                    f"{call_name} policyDocument is not valid JSON: {exc!r}. "
                    f"Raw value: {raw[:200]!r}"
                )
            assert actual_doc == expected_doc, (
                f"{call_name} policyDocument does NOT match "
                f"the {call.get('policyName')!r} renderer for {stage!r}. "
                f"Actual (first 300 chars): {json.dumps(actual_doc)[:300]}\n"
                f"Expected (first 300 chars): {json.dumps(expected_doc)[:300]}\n"
                "The implementation must call render_device_policy rather than "
                "embedding its own document (spec § Design 1: one source of truth). "
                "Fix T2.1."
            )


# ── TestScopedProvisioning ────────────────────────────────────────────────────

class TestScopedProvisioning:
    """Spec § Design 2 — new provisioning behaviour."""

    def test_attach_thing_principal_uses_exclusive_type(self):
        """attach_thing_principal must be called with thingPrincipalType='EXCLUSIVE_THING'.

        Spec Design 2:
          "attach_thing_principal(..., thingPrincipalType='EXCLUSIVE_THING')."

        The current code calls attach_thing_principal without that parameter.
        This test will fail until the implementation is updated (Group 2 T2.1).
        """
        _, stubber, capture = _make_stubber()
        try:
            vehicle_item = _call_issue_certificate(capture)
        finally:
            stubber.deactivate()

        # C2: assert the function succeeded — if it swallowed an exception the
        # kwargs checks below are vacuous.
        assert vehicle_item.get("hasCertificate") is True, (
            "hasCertificate is not True; the function raised and swallowed an exception. "
            f"certificateError={vehicle_item.get('certificateError')!r}. "
            "Check that all Stubber responses were consumed without raising."
        )
        assert "certificateError" not in vehicle_item, (
            f"certificateError was set: {vehicle_item.get('certificateError')!r}"
        )
        stubber.assert_no_pending_responses()

        calls = capture.recorded.get("attach_thing_principal", [])
        assert calls, "attach_thing_principal was never called."

        principal_types = [c.get("thingPrincipalType") for c in calls]
        assert "EXCLUSIVE_THING" in principal_types, (
            f"attach_thing_principal was not called with "
            f"thingPrincipalType='EXCLUSIVE_THING'. "
            f"Recorded calls: {calls}. "
            f"Implement exclusive thing association (spec § Design 2)."
        )

    def test_vehicle_id_attribute_set_on_thing(self):
        """create_thing or update_thing must set the vehicleId attribute.

        Spec Design 2:
          "create_thing(thingName=vin, attributePayload={'attributes':
           {'vehicleId': vehicle_id}}), and update_thing to set the
           attribute when the thing already exists."

        The current code calls create_thing without attributePayload.
        This test will fail until the implementation is updated.
        """
        _, stubber, capture = _make_stubber()
        try:
            vehicle_item = _call_issue_certificate(capture)
        finally:
            stubber.deactivate()

        # C2: assert success before checking kwargs.
        assert vehicle_item.get("hasCertificate") is True, (
            "hasCertificate is not True; the function raised and swallowed an exception. "
            f"certificateError={vehicle_item.get('certificateError')!r}"
        )
        assert "certificateError" not in vehicle_item, (
            f"certificateError was set: {vehicle_item.get('certificateError')!r}"
        )
        stubber.assert_no_pending_responses()

        all_thing_calls = (
            capture.recorded.get("create_thing", [])
            + capture.recorded.get("update_thing", [])
        )
        vehicle_id_set = any(
            c.get("attributePayload", {}).get("attributes", {}).get("vehicleId")
            == _VEHICLE_ID
            for c in all_thing_calls
        )
        assert vehicle_id_set, (
            f"Neither create_thing nor update_thing was called with "
            f"attributePayload containing vehicleId={_VEHICLE_ID!r}. "
            f"Recorded thing calls: {all_thing_calls}. "
            f"Implement thing attribute setting (spec § Design 2)."
        )

    def test_scoped_policy_attached_not_legacy(self):
        """attach_principal_policy must use CMS-Vehicle-IoT-Policy-Scoped, not legacy.

        Spec Design 2 / Spec Constraint:
          "attaches CMS-Vehicle-IoT-Policy-Scoped"
          "Stop attaching the legacy policy."
          "Do not write the new document into CMS-Vehicle-IoT-Policy."

        Also checks create_policy, per review.md W6: "create_policy,
        create_policy_version and delete_policy_version are never checked for
        policyName".  With W6 fix the create_policy check is now here.

        The current code uses 'CMS-Vehicle-IoT-Policy' everywhere.
        This test will fail until the implementation is updated.
        """
        _, stubber, capture = _make_stubber()
        try:
            vehicle_item = _call_issue_certificate(capture)
        finally:
            stubber.deactivate()

        # C2: assert success before checking kwargs.
        assert vehicle_item.get("hasCertificate") is True, (
            "hasCertificate is not True; the function raised and swallowed an exception. "
            f"certificateError={vehicle_item.get('certificateError')!r}"
        )
        assert "certificateError" not in vehicle_item, (
            f"certificateError was set: {vehicle_item.get('certificateError')!r}"
        )
        stubber.assert_no_pending_responses()

        # -- create_policy: must use the scoped name (W6 extension) --
        create_policy_calls = capture.recorded.get("create_policy", [])
        for call in create_policy_calls:
            assert call.get("policyName") != _LEGACY_POLICY_NAME, (
                f"create_policy was called with legacy policyName={call['policyName']!r}. "
                f"Spec Constraint: 'Do not write the new document into "
                f"CMS-Vehicle-IoT-Policy' — attach the scoped policy instead."
            )

        # -- attach_principal_policy: must use scoped name, never legacy --
        attach_calls = capture.recorded.get("attach_principal_policy", [])
        assert attach_calls, "attach_principal_policy was never called."

        policy_names = [c.get("policyName") for c in attach_calls]

        assert _SCOPED_POLICY_NAME in policy_names, (
            f"attach_principal_policy was not called with "
            f"policyName={_SCOPED_POLICY_NAME!r}. "
            f"Got: {policy_names}. "
            f"Implement scoped-policy attachment (spec § Design 2)."
        )
        assert _LEGACY_POLICY_NAME not in policy_names, (
            f"attach_principal_policy was called with the legacy "
            f"{_LEGACY_POLICY_NAME!r}. New enrollments must ONLY attach "
            f"the scoped policy (spec § Design 2, 'Stop attaching the legacy policy')."
        )

    def test_stubber_validates_kwargs_not_positional(self):
        """A real botocore IoT client raises ParamValidationError for unknown kwargs.

        This proves IotCallCapture wraps a real botocore IoT client (not MagicMock),
        because MagicMock silently accepts any kwargs while botocore validates the
        operation's parameter model and raises ParamValidationError on unknown keys.

        W8 fix: uses ``_make_iot_client()`` (botocore) instead of
        ``_real_boto3.client(...)``, so this self-check passes even when
        ``sys.modules['boto3']`` holds a MagicMock from another test module.

        After the C2 fix, _tracked records only AFTER a successful call, so a
        ParamValidationError before the Stubber is consulted does NOT add a
        phantom entry to capture.recorded — the failure surface is visible to
        post-call assertions.
        """
        # Use a real botocore IoT client directly (Stubber not needed for this
        # check — ParamValidationError is raised before the Stubber's intercept
        # point).
        raw_client = _make_iot_client()
        with pytest.raises(ParamValidationError):
            raw_client.create_thing(
                thingName="test-thing-name",
                unknownParameter="this-should-not-be-accepted",
            )

        # Also confirm that IotCallCapture._client is a real botocore IoT client
        # (not a MagicMock) via its service model.
        _, stubber, capture = _make_stubber()
        stubber.deactivate()
        assert hasattr(capture._client, "meta"), (
            "IotCallCapture._client should wrap a real botocore IoT client (has .meta)."
        )
        assert capture._client.meta.service_model.service_name == "iot", (
            "IotCallCapture._client's service model should be 'iot'."
        )

    def test_legacy_policy_name_never_used_on_drift_branch(self):
        """On the drift branch, create_policy_version and attach_principal_policy
        must NOT use CMS-Vehicle-IoT-Policy.

        Spec Constraint:
          "Do not write the new document into CMS-Vehicle-IoT-Policy."

        The drift branch fires when create_policy raises ResourceAlreadyExistsException:
        the code reads the live version, finds it differs, and calls
        create_policy_version to republish, then attach_principal_policy.
        All three operations must use CMS-Vehicle-IoT-Policy-Scoped.

        The current code uses 'CMS-Vehicle-IoT-Policy' as shared_policy_name for all
        operations on every branch.  This test fails until T2.1 changes that.
        """
        _, stubber, capture = _make_drift_branch_stubber()
        try:
            vehicle_item = _call_issue_certificate(capture)
        finally:
            stubber.deactivate()

        # C2: the function must have run to completion.
        assert vehicle_item.get("hasCertificate") is True, (
            "hasCertificate is not True; the function raised and swallowed an exception "
            "on the drift branch. "
            f"certificateError={vehicle_item.get('certificateError')!r}. "
            "Ensure create_policy_version and get_policy calls succeed."
        )
        assert "certificateError" not in vehicle_item, (
            f"certificateError was set: {vehicle_item.get('certificateError')!r}"
        )
        stubber.assert_no_pending_responses()

        # create_policy raised (not recorded after C2 fix) — check the calls
        # that DO succeed on this branch.

        # create_policy_version — must use scoped name
        cpv_calls = capture.recorded.get("create_policy_version", [])
        assert cpv_calls, (
            "create_policy_version was never called on the drift branch. "
            "The test stubber returns a different live document to trigger the "
            "version-update path; if this assertion fails the function took the "
            "'already up-to-date' branch instead."
        )
        for call in cpv_calls:
            assert call.get("policyName") != _LEGACY_POLICY_NAME, (
                f"create_policy_version used legacy policyName={call['policyName']!r}. "
                f"Expected {_SCOPED_POLICY_NAME!r} (spec Constraint: never write "
                f"into CMS-Vehicle-IoT-Policy). Fix T2.1."
            )

        # attach_principal_policy — must use scoped name on the drift branch too
        attach_calls = capture.recorded.get("attach_principal_policy", [])
        assert attach_calls, "attach_principal_policy was never called."
        for call in attach_calls:
            assert call.get("policyName") != _LEGACY_POLICY_NAME, (
                f"attach_principal_policy used legacy policyName={call['policyName']!r} "
                f"on the drift branch. Expected {_SCOPED_POLICY_NAME!r}. Fix T2.1."
            )

    def test_existing_thing_sets_vehicle_id_attribute_via_update_thing(self):
        """When create_thing raises ResourceAlreadyExistsException, update_thing
        must be called to set the vehicleId attribute.

        Spec Design 2:
          "create_thing(thingName=vin, ...) — swallow AlreadyExists"
          "update_thing(thingName=vin, attributePayload={'attributes':
           {'vehicleId': vehicle_id}}, merge=True)"

        All 22 live things already exist; every re-enrollment takes this path.
        The current code catches the AlreadyExists exception but does NOT call
        update_thing, so the vehicleId attribute is never set.

        Implementation note: the Stubber places update_thing in the slot
        immediately after the create_thing error.  With the current code (which
        calls create_policy next), the Stubber raises StubAssertionError, which
        is re-raised by the policy block and caught by the outer except, setting
        hasCertificate=False.  The test fails at the update_thing assertion (no
        recorded calls) or at the hasCertificate assertion.  After T2.1 fixes
        this, update_thing is called in the right slot and all assertions pass.
        """
        _, stubber, capture = _make_existing_thing_stubber()
        try:
            vehicle_item = _call_issue_certificate(capture)
        finally:
            stubber.deactivate()

        # Primary assertion: update_thing was called with the vehicleId attribute.
        # Check this BEFORE hasCertificate so the message is maximally informative.
        update_calls = capture.recorded.get("update_thing", [])
        has_vehicle_id_set = any(
            c.get("attributePayload", {}).get("attributes", {}).get("vehicleId")
            == _VEHICLE_ID
            for c in update_calls
        )
        assert has_vehicle_id_set, (
            f"update_thing was not called with attributePayload containing "
            f"vehicleId={_VEHICLE_ID!r}. "
            f"Recorded update_thing calls: {update_calls}. "
            f"The existing-thing path must call update_thing to set the vehicleId "
            f"attribute (spec § Design 2). Fix T2.1."
        )

        # merge=True so existing attributes on the thing are preserved, not replaced.
        assert any(
            c.get("attributePayload", {}).get("merge") is True
            for c in update_calls
        ), (
            f"update_thing was not called with attributePayload.merge=True. "
            f"Recorded update_thing calls: {update_calls}. "
            f"Use merge=True to preserve other thing attributes (spec § Design 2)."
        )

        # C2: the function must have run to completion after the attribute update.
        assert vehicle_item.get("hasCertificate") is True, (
            "hasCertificate is not True; the function raised and swallowed an exception. "
            f"certificateError={vehicle_item.get('certificateError')!r}. "
            "After adding the update_thing call, ensure the remaining Stubber "
            "responses (create_policy, attach_thing_principal, attach_principal_policy) "
            "are consumed in the correct order."
        )
        assert "certificateError" not in vehicle_item, (
            f"certificateError was set: {vehicle_item.get('certificateError')!r}"
        )


# ── TestProvisioningDocument ──────────────────────────────────────────────────

class TestProvisioningDocument:
    """C3 (review.md Cycle 2): policyDocument == render_device_policy on every flow.

    Each test calls ``_assert_provisioning_correct`` which asserts all six
    provisioning properties (hasCertificate, EXCLUSIVE_THING, vehicleId,
    scoped name, no legacy name, policyDocument equality) in a single place.

    Running the helper over all three Stubber flows ensures that the four C3
    mutants of a correct T2.1 implementation each fail at least one test:

      Mutant 1 — broad document under the scoped name
                 Fails: test_new_thing_provisioning_all_properties,
                        test_existing_thing_provisioning_all_properties,
                        test_drift_branch_provisioning_all_properties
                 (policyDocument check in assertion 6 fails on every flow)

      Mutant 2 — legacy name on the existing-thing branch
                 Fails: test_existing_thing_provisioning_all_properties
                 (scoped-name check in assertion 4 catches the legacy name)

      Mutant 3 — NON_EXCLUSIVE_THING
                 Fails: test_new_thing_provisioning_all_properties,
                        test_existing_thing_provisioning_all_properties,
                        test_drift_branch_provisioning_all_properties
                 (EXCLUSIVE_THING check in assertion 2 fails on every flow)

      Mutant 4 — no policy attached on the existing-thing branch
                 Fails: test_existing_thing_provisioning_all_properties
                 (assert _SCOPED_POLICY_NAME in app_policy_names in assertion 5)

    In the repo's red phase (iot_device_policy.py absent):
      - test_new_thing and test_drift_branch fail at assertion 2 (EXCLUSIVE_THING
        not passed by current code), before reaching the policyDocument check.
      - test_existing_thing fails at assertion 1 (hasCertificate=False because
        the StubAssertionError from the missing update_thing call is swallowed).
    """

    def test_new_thing_provisioning_all_properties(self):
        """New-thing flow: all six _assert_provisioning_correct properties.

        Uses _make_stubber() (create_thing succeeds on first call).
        Fails in red phase at EXCLUSIVE_THING (assertion 2).
        """
        _, stubber, capture = _make_stubber()
        try:
            vehicle_item = _call_issue_certificate(capture)
        finally:
            stubber.deactivate()
        _assert_provisioning_correct(vehicle_item, stubber, capture, stage="staging")

    def test_new_thing_provisioning_prod_stage(self):
        """Same as the new-thing flow, rendered for prod (review Cycle 3 W11).

        A main_api that ignores the stage and always renders staging would publish
        ``cms_staging_*`` basic-ingest resources on a prod stack; this test catches it.
        """
        _, stubber, capture = _make_stubber()
        try:
            vehicle_item = _call_issue_certificate(capture, stage="prod")
        finally:
            stubber.deactivate()
        _assert_provisioning_correct(vehicle_item, stubber, capture, stage="prod")

    def test_existing_thing_provisioning_all_properties(self):
        """Existing-thing flow: all six _assert_provisioning_correct properties.

        Uses _make_existing_thing_stubber() (create_thing raises AlreadyExists).
        Fails in red phase at hasCertificate=False (assertion 1) because
        update_thing is not called and the Stubber raises StubAssertionError.
        After T2.1: catches mutants 2 (legacy name), 3 (NON_EXCLUSIVE_THING)
        and 4 (no policy attached), all on the existing-thing branch.
        """
        _, stubber, capture = _make_existing_thing_stubber()
        try:
            vehicle_item = _call_issue_certificate(capture)
        finally:
            stubber.deactivate()
        _assert_provisioning_correct(vehicle_item, stubber, capture, stage="staging")

    def test_drift_branch_provisioning_all_properties(self):
        """Drift-branch flow: all six _assert_provisioning_correct properties.

        Uses _make_drift_branch_stubber() (create_policy raises AlreadyExists).
        Fails in red phase at EXCLUSIVE_THING (assertion 2).
        After T2.1: catches mutant 1 (broad document) on the drift path via the
        policyDocument check on create_policy_version.
        """
        _, stubber, capture = _make_drift_branch_stubber()
        try:
            vehicle_item = _call_issue_certificate(capture)
        finally:
            stubber.deactivate()
        _assert_provisioning_correct(vehicle_item, stubber, capture, stage="staging")


# ── TestOperatorPathParity ────────────────────────────────────────────────────
#
# Spec 2026-10-09-provision-vehicle-certificate D8 retired
# deployment/scripts/backfill_veh_vo_001_cert.py (the class that stood here,
# TestBackfillParity, pinned that script's own copy of the provisioning sequence).
# Its replacement, deployment/scripts/provision_vehicle_certificate.py, carries no
# sequence of its own: it calls vehicle_cert_provision.provision_for_operator, whose
# writer is built from iot_device_policy.post_mint_provision. The runtime proof that
# the operator path renders the scoped policy from render_device_policy(stage), uses
# EXCLUSIVE_THING and makes the creation path's calls in the creation path's order is
# in tests/provision_cert_moto_cases.py (test_shared_helper_writer_matches_the_creation_writer,
# test_operator_path_policy_document_is_rendered_for_its_stage).

class TestOperatorPathParity:
    """Spec 2026-10-01 § Design 1 — no hand-maintained copy of the policy document."""

    def test_operator_cli_has_no_policy_document_or_sequence_of_its_own(self):
        with open(_OPERATOR_CLI_PATH, encoding="utf-8") as fh:
            source = fh.read()
        for forbidden in ("_SHARED_POLICY_DOCUMENT", "create_keys_and_certificate",
                          "attach_thing_principal", "create_policy", '"Statement"'):
            assert forbidden not in source, forbidden
        assert "provision_for_operator" in source

    def test_retired_backfill_script_is_gone(self):
        assert not os.path.exists(os.path.join(
            _REPO_ROOT, "deployment", "scripts", "backfill_veh_vo_001_cert.py"))



# ── TestVehicleIdUniqueness ───────────────────────────────────────────────────

class TestVehicleIdUniqueness:
    """S1.1 (security-review.md Cycle 1, W1) — vehicleId must be unique across things.

    Spec § Design 2 requires two ``list_things`` calls per enrollment:

    1. **Pre-mint check**: before ``create_keys_and_certificate``,
       ``list_things(attributeName="vehicleId", attributeValue=vid)`` (exact
       match, every page). If any thing other than this VIN already carries
       the same vehicleId, refuse immediately: no certificate minted, no
       policy attached, ``hasCertificate=False``, ``certificateError`` set.

    2. **Post-write re-check**: after setting the attribute via ``create_thing``
       or ``update_thing``, list again. If more than one thing now carries the
       vehicleId (concurrent enrollment race), remove this thing's attribute
       (``update_thing(... attributePayload={"attributes":{"vehicleId":""}
       ...})``) and fail the same way.

    All three tests are RED with the current ``index.py`` because:
    - The Stubber places ``list_things`` as slot 1 (pre-mint).
    - The current code calls ``create_keys_and_certificate`` first.
    - Stubber raises ``StubResponseError`` (operation mismatch).
    - The test's FIRST assertion (``list_things`` was called) therefore fails.
    """

    # ── Helpers ────────────────────────────────────────────────────────────────

    @staticmethod
    def _assert_list_things_exact_match(recorded_lt_calls, *, expected_count=None):
        """Assert that every list_things call used exact-match semantics.

        Checks:
        - attributeName == "vehicleId"
        - attributeValue == _VEHICLE_ID
        - usePrefixAttributeValue is not True
        """
        for i, lt in enumerate(recorded_lt_calls):
            assert lt.get("attributeName") == "vehicleId", (
                f"list_things call {i}: attributeName={lt.get('attributeName')!r}; "
                "expected 'vehicleId'."
            )
            assert lt.get("attributeValue") == _VEHICLE_ID, (
                f"list_things call {i}: attributeValue={lt.get('attributeValue')!r}; "
                f"expected {_VEHICLE_ID!r}. Exact-match required."
            )
            assert lt.get("usePrefixAttributeValue") is not True, (
                f"list_things call {i}: usePrefixAttributeValue=True was passed; "
                "spec § Design 2 requires exact-match, not prefix-match. "
                "(security-review.md Cycle 1 Accept 5)"
            )
        if expected_count is not None:
            assert len(recorded_lt_calls) == expected_count, (
                f"Expected {expected_count} list_things call(s), got "
                f"{len(recorded_lt_calls)}: {recorded_lt_calls}"
            )

    # ── Test 1: pre-mint duplicate refuses ───────────────────────────────────

    def test_pre_mint_duplicate_refuses_enrollment(self):
        """Pre-mint list_things returning another thing → certificate never minted.

        Spec § Design 2:
          "Before minting a certificate, list_things(attributeName='vehicleId',
           attributeValue=vid) (exact match, every page). If any thing other
           than this VIN carries it, refuse: no certificate minted, no policy
           attached, certificateError set."

        Stubber queue: only the pre-mint list_things with a duplicate result.
        (No create_keys_and_certificate response is queued: the correct
        implementation never calls it, so the Stubber stays satisfied.)

        RED with current index.py:
          The current code calls create_keys_and_certificate first.
          The Stubber has list_things queued → StubResponseError → hasCertificate=False.
          BUT: the FIRST assertion checks that list_things WAS CALLED, which
          fails immediately (list_things never recorded) → RED.

        GREEN with T2.1:
          Calls list_things → gets duplicate → refuses (no ckac) → all pass.
        """
        _OTHER_VIN = "1MRDNOTHER00000099"  # synthetic, different from _VIN
        iot = _make_iot_client()
        stubber = Stubber(iot)
        # Pre-mint check: a DIFFERENT thing already carries this vehicleId.
        stubber.add_response(
            "list_things",
            {"things": [{"thingName": _OTHER_VIN}]},
        )
        # No create_keys_and_certificate queued: the correct implementation
        # must refuse before calling it.
        stubber.activate()
        capture = IotCallCapture(iot)
        try:
            vehicle_item = _call_issue_certificate(capture)
        finally:
            stubber.deactivate()

        # 1. FIRST: assert list_things was called (fails with current code → RED).
        lt_calls = capture.recorded.get("list_things", [])
        assert len(lt_calls) >= 1, (
            "list_things was never called; the pre-mint uniqueness check is absent. "
            "Spec § Design 2: 'Before minting a certificate, list_things(...). "
            "If any thing other than this VIN carries it, refuse.' "
            "Implement the pre-mint check (T2.1, security-review.md Cycle 1 W1)."
        )
        self._assert_list_things_exact_match(lt_calls)

        # 2. create_keys_and_certificate must NOT have been called.
        ckac_calls = capture.recorded.get("create_keys_and_certificate", [])
        assert not ckac_calls, (
            f"create_keys_and_certificate was called despite a duplicate vehicleId "
            f"being found in the pre-mint check. The function must refuse before "
            f"minting the certificate. Calls recorded: {ckac_calls}"
        )

        # 3. attach_principal_policy must NOT have been called.
        app_calls = capture.recorded.get("attach_principal_policy", [])
        assert not app_calls, (
            f"attach_principal_policy was called despite a pre-mint duplicate. "
            f"No policy should be attached when enrollment is refused. "
            f"Calls: {app_calls}"
        )

        # 4. hasCertificate must be False and certificateError must be set.
        assert vehicle_item.get("hasCertificate") is False, (
            f"hasCertificate is {vehicle_item.get('hasCertificate')!r}; "
            "expected False when the pre-mint check finds a duplicate vehicleId. "
            f"vehicle_item: {vehicle_item}"
        )
        assert "certificateError" in vehicle_item, (
            "certificateError was not set after refusing a duplicate vehicleId. "
            "Spec § Design 2: 'certificateError set'. "
            f"vehicle_item: {vehicle_item}"
        )

    # ── Test 2: post-write duplicate removes attribute and refuses ────────────

    def test_post_write_duplicate_removes_attribute_and_refuses(self):
        """Post-write list_things returning two things → attribute removed, no cert.

        Spec § Design 2:
          "After setting the attribute, list again; if more than one thing
           carries it, remove this thing's attribute and fail the same way.
           Two concurrent enrollments with one vehicleId therefore both fail
           closed."

        Stubber queue (correct implementation order):
          list_things (pre-mint, empty) → create_keys_and_certificate →
          create_thing → list_things (post-write, two things) →
          update_thing (attribute removal)

        RED with current index.py:
          The first Stubber slot is list_things; current code calls
          create_keys_and_certificate first → StubResponseError.
          The FIRST assertion (list_things called at least twice) fails → RED.

        GREEN with T2.1:
          Pre-mint clear → ckac → create_thing → post-write sees two things →
          update_thing removes attribute → refuses.
        """
        _OTHER_VIN = "1MRDNOTHER00000088"
        iot = _make_iot_client()
        stubber = Stubber(iot)

        # 1. Pre-mint: empty — no pre-existing duplicate.
        stubber.add_response("list_things", {"things": []})
        # 2. create_keys_and_certificate.
        stubber.add_response(
            "create_keys_and_certificate",
            {
                "certificateId": _CERT_ID,
                "certificateArn": _CERT_ARN,
                "certificatePem": "-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----",
                "keyPair": {"PublicKey": "PUBKEY", "PrivateKey": "PRIVKEY"},
            },
        )
        # 3. create_thing — succeeds (new thing).
        stubber.add_response("create_thing_type", _THING_TYPE_RESPONSE)  # SDV OTA D4
        stubber.add_response("describe_thing_type", _THING_TYPE_DESCRIBE)
        stubber.add_response("create_thing", {})
        # 4. Post-write: TWO things carry the vehicleId → concurrent-enrollment race.
        stubber.add_response(
            "list_things",
            {
                "things": [
                    {"thingName": _VIN},
                    {"thingName": _OTHER_VIN},
                ]
            },
        )
        # 5. update_thing — attribute removal (T2.1 must call this to clear vehicleId).
        stubber.add_response("update_thing", {})
        # No create_policy / attach_thing_principal / attach_principal_policy queued:
        # the correct implementation refuses before reaching those calls.
        stubber.activate()
        capture = IotCallCapture(iot)
        try:
            vehicle_item = _call_issue_certificate(capture)
        finally:
            stubber.deactivate()

        # 1. FIRST: assert list_things was called at least twice (fails → RED with
        #    current code).
        lt_calls = capture.recorded.get("list_things", [])
        assert len(lt_calls) >= 2, (
            f"list_things was called {len(lt_calls)} time(s); expected at least 2 "
            "(pre-mint check + post-write re-check). "
            "Implement both checks (spec § Design 2 / security-review.md Cycle 1 W1)."
        )
        self._assert_list_things_exact_match(lt_calls)

        # 2. update_thing must have been called to remove the vehicleId attribute.
        update_calls = capture.recorded.get("update_thing", [])
        attribute_removed = any(
            c.get("thingName") == _VIN
            for c in update_calls
        )
        assert attribute_removed, (
            "update_thing was not called on this VIN to remove the vehicleId attribute "
            "after the post-write re-check found a duplicate. "
            f"Recorded update_thing calls: {update_calls}. "
            "Spec § Design 2: 'remove this thing's attribute and fail the same way.'"
        )

        # 3. No policy should have been attached.
        app_calls = capture.recorded.get("attach_principal_policy", [])
        assert not app_calls, (
            "attach_principal_policy was called despite the post-write duplicate check "
            f"finding a conflict. Calls: {app_calls}"
        )

        # 4. hasCertificate must be False and certificateError must be set.
        assert vehicle_item.get("hasCertificate") is False, (
            f"hasCertificate is {vehicle_item.get('hasCertificate')!r}; "
            "expected False after a post-write duplicate vehicleId is detected. "
            f"vehicle_item: {vehicle_item}"
        )
        assert "certificateError" in vehicle_item, (
            "certificateError was not set after post-write duplicate detection. "
            f"vehicle_item: {vehicle_item}"
        )

    # ── Test 3: paginated list_things is followed to end ─────────────────────

    def test_paginated_list_things_followed_to_end(self):
        """Pre-mint list_things pagination is followed: duplicate on page 2 is caught.

        Spec § Design 2:
          "list_things(... exact match, every page). If any thing other than
           this VIN carries it, refuse."

        Stubber queue: two list_things calls:
          - Page 1: empty things list + nextToken (more pages follow).
          - Page 2: the duplicate appears (nextToken absent → last page).

        A mutant that reads only the first page would see no duplicate and
        proceed to mint the certificate; this test catches that mutant.

        RED with current index.py:
          First Stubber slot is list_things (page 1); current code calls
          create_keys_and_certificate first → StubResponseError.
          FIRST assertion (list_things called at least twice) fails → RED.

        GREEN with T2.1 (correct pagination):
          Page 1 → nextToken → page 2 → duplicate found → refuse.
        """
        _OTHER_VIN = "1MRDNOTHER00000077"
        iot = _make_iot_client()
        stubber = Stubber(iot)

        # Page 1: empty + nextToken
        stubber.add_response(
            "list_things",
            {"things": [], "nextToken": "page-2-token"},
        )
        # Page 2: duplicate is on this page (no nextToken → last page)
        stubber.add_response(
            "list_things",
            {"things": [{"thingName": _OTHER_VIN}]},
        )
        # No create_keys_and_certificate queued: correct implementation refuses.
        stubber.activate()
        capture = IotCallCapture(iot)
        try:
            vehicle_item = _call_issue_certificate(capture)
        finally:
            stubber.deactivate()

        # 1. FIRST: assert list_things was called at least twice (pages 1 and 2).
        lt_calls = capture.recorded.get("list_things", [])
        assert len(lt_calls) >= 2, (
            f"list_things was called {len(lt_calls)} time(s); expected at least 2 "
            "(page 1 + page 2 following the nextToken). "
            "Implement pagination in the pre-mint uniqueness check — a function "
            "that only reads the first page would miss this duplicate. "
            "(spec § Design 2: 'every page'; security-review.md Cycle 1 Accept 4)"
        )
        self._assert_list_things_exact_match(lt_calls)

        # Page 2 call must have passed nextToken.
        page2_calls = [lt for lt in lt_calls if lt.get("nextToken")]
        assert page2_calls, (
            "No list_things call was made with a nextToken argument. "
            "The implementation must follow the nextToken from page 1 to fetch page 2. "
            f"All list_things calls: {lt_calls}. "
            "(security-review.md Cycle 1 Accept 4: paginated list_things followed)"
        )

        # 2. create_keys_and_certificate must NOT have been called (duplicate found on
        #    page 2).
        ckac_calls = capture.recorded.get("create_keys_and_certificate", [])
        assert not ckac_calls, (
            "create_keys_and_certificate was called despite a duplicate vehicleId "
            f"being found on page 2. An implementation that ignores nextToken would "
            "not find the duplicate and would proceed to mint. Calls: {ckac_calls}"
        )

        # 3. hasCertificate False and certificateError set.
        assert vehicle_item.get("hasCertificate") is False, (
            f"hasCertificate is {vehicle_item.get('hasCertificate')!r}; "
            "expected False. "
            f"vehicle_item: {vehicle_item}"
        )
        assert "certificateError" in vehicle_item, (
            "certificateError was not set after detecting a duplicate on page 2. "
            f"vehicle_item: {vehicle_item}"
        )


class TestHelperParityWithMainApi:
    """G2F.5 Accept 3 (review Group 2 W19): main_api's inline provisioning and the
    shared helper used by the backfill and the injector make the same IoT calls,
    with the same arguments, in the same order, for the same input.

    main_api keeps its inline copy because index.py is shared with other active
    specs; this test is what keeps the two from drifting apart.
    """

    @staticmethod
    def _load_helper():
        path = os.path.join(_HANDLER_DIR, "iot_device_policy.py")
        if not os.path.isfile(path):
            pytest.fail("iot_device_policy.py not found")
        spec = importlib.util.spec_from_file_location("_iot_pol_parity", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        return mod

    @staticmethod
    def _normalise(seq):
        out = []
        for op, kw in seq:
            kw = dict(kw)
            if "policyDocument" in kw:
                kw["policyDocument"] = json.loads(kw["policyDocument"])
            out.append((op, kw))
        return out

    @pytest.mark.parametrize("flow", ["new_thing", "existing_thing"])
    def test_same_calls_same_order(self, flow):
        helper = self._load_helper()
        make = _make_stubber if flow == "new_thing" else _make_existing_thing_stubber

        _, s1, main_cap = make()
        try:
            vehicle_item = _call_issue_certificate(main_cap, stage="staging")
        finally:
            s1.deactivate()
        assert vehicle_item.get("hasCertificate") is True, vehicle_item.get("certificateError")

        _, s2, helper_cap = make()
        try:
            helper.check_vehicleid_unique(helper_cap, _VEHICLE_ID, _VIN)
            cert = helper_cap.create_keys_and_certificate(setAsActive=True)
            helper.post_mint_provision(
                helper_cap, "staging", _VIN, _VEHICLE_ID, cert["certificateArn"],
                thing_type_name=_THING_TYPE, sim_clients=True,
            )
            s2.assert_no_pending_responses()
        finally:
            s2.deactivate()

        assert self._normalise(helper_cap.sequence) == self._normalise(main_cap.sequence)



# ---------------------------------------------------------------------------
# W1 failing tests (review Group 2, g2-cycle1): secret ordering + cleanup logging
# ---------------------------------------------------------------------------


class TestCertKeyDeliveryOrder:
    """W1: store_material must come BEFORE IoT provisioning (spec § D4).

    Failing tests added before the fix (review g2-cycle1.md W1).
    """

    def test_secret_written_before_thing_provisioned(self):
        """store_material must be called before attach_thing_principal.

        Fails in the current code because store_material is placed after the
        attach calls.  After the W1 fix (move store_material above create_thing),
        sm_pos <= atp_pos and the test passes.
        """
        _, stubber, capture = _make_stubber()
        sm_called_when_iot_seq_len: list[int] = []

        import vehicle_cert_store as _vcs_mod
        original_sm = _vcs_mod.store_material

        def _spy(*args, **kw):
            # Record how many IoT calls have already succeeded.
            sm_called_when_iot_seq_len.append(len(capture.sequence))
            return (
                "arn:aws:secretsmanager:us-east-1:123456789012:secret:"
                "cms/staging/vehicle-cert/MRDN0000000000001-ABCDEF"
            )

        _vcs_mod.store_material = _spy
        try:
            vehicle_item = _call_issue_certificate(capture)
        finally:
            _vcs_mod.store_material = original_sm
            stubber.deactivate()

        assert vehicle_item.get("hasCertificate") is True, vehicle_item.get("certificateError")
        assert sm_called_when_iot_seq_len, "store_material was never called"
        sm_pos = sm_called_when_iot_seq_len[0]

        atp_positions = [
            i for i, (op, _kw) in enumerate(capture.sequence)
            if op == "attach_thing_principal"
        ]
        assert atp_positions, "attach_thing_principal was never called"
        atp_pos = atp_positions[0]  # 0-indexed position in sequence

        assert sm_pos <= atp_pos, (
            f"store_material was called when the IoT sequence had {sm_pos} entries, "
            f"but attach_thing_principal was IoT call #{atp_pos + 1}. "
            "Spec § D4 requires: mint → secret → provision → row. "
            "Move store_material above create_thing / create_policy / attach_thing_principal."
        )

    def test_cleanup_failure_is_logged_not_swallowed(self, capsys):
        """W1 (decisions.md 2026-10-04 W5 ruling): on a failed secret write,
        main_api must NOT call UpdateCertificate or DeleteCertificate, and must
        log the orphan cert ID prefix so operators can clean it up.

        Before the W5 ruling, the code retired the just-minted cert via
        update_certificate; the test set a side_effect sentinel and asserted it
        was logged.  The ruling dropped the IoT cleanup grant and the calls:
        the orphan has no thing and no policy, so it cannot authenticate any
        device, and the rotation script's --phase plan shows it as an ACTIVE
        cert with no thing.

        After the fix: update_certificate and delete_certificate are never
        called; the orphan cert ID prefix is logged instead.
        """
        iot_mock = mock.MagicMock()
        iot_mock.list_things.return_value = {"things": [], "nextToken": None}
        iot_mock.create_keys_and_certificate.return_value = {
            "certificateId": _CERT_ID,
            "certificateArn": _CERT_ARN,
            "certificatePem": "-----BEGIN CERTIF" "ICATE-----\nFAKE\n-----END CERTIF" "ICATE-----",
            "keyPair": {"PublicKey": "PUB", "PrivateKey": "PRIV"},
        }
        _ResourceAlreadyExists = type("ResourceAlreadyExistsException", (Exception,), {})
        iot_mock.exceptions.ResourceAlreadyExistsException = _ResourceAlreadyExists
        iot_mock.create_thing.return_value = {}
        # Do NOT set update_certificate.side_effect — the W5 ruling means it
        # is never called; if it were called, the test would fail at
        # assert_not_called() below.

        import vehicle_cert_store as _vcs_mod
        original_sm = _vcs_mod.store_material

        def _fail_store(*args, **kw):
            raise RuntimeError("SM_WRITE_FAIL")

        _vcs_mod.store_material = _fail_store
        try:
            vehicle_item = _call_issue_certificate(iot_mock)
        finally:
            _vcs_mod.store_material = original_sm

        # W5 ruling: no IoT cleanup calls on secret write failure.
        iot_mock.update_certificate.assert_not_called()
        iot_mock.delete_certificate.assert_not_called()

        assert vehicle_item.get("hasCertificate") is False, (
            "hasCertificate must be False when secret write fails"
        )
        out, _ = capsys.readouterr()
        assert "orphan certificate" in out, (
            "W1: the orphan cert ID prefix must be logged on secret write failure. "
            f"stdout was: {out!r}"
        )
        assert _CERT_ID[:8] in out, (
            f"W1: orphan cert prefix {_CERT_ID[:8]!r} must appear in the log. "
            f"stdout was: {out!r}"
        )


# ── Retire CMS-FLEET-MODEL: the route's loader and writer refuse a non-ACTIVE model (D2, M24) ──
# Spec .kiro/specs/2026-12-07-retire-cms-fleet-model/spec.md § D2. The route passes
# ``index._load_model_manifest`` (highest ACTIVE version; None when every row is non-ACTIVE)
# and ``index._issue_vehicle_certificate`` as the writer. A vehicle that already names a
# RETIRED- or DRAFT-only model must be refused 409 ``model_manifest_not_active`` before any
# IoT call. Today ``resolve_model_manifest`` returns early for a vehicle that names a model
# and never calls the loader, so the flow reaches IoT (the Stubber has nothing queued and
# raises) instead of refusing.

_D2_VIN = "1MRDNTEST00000077"
_D2_VEHICLE_ID = "MRDN0000000000077"


class _D2ModelTable:
    def __init__(self, rows):
        self.rows = rows

    def scan(self, **kwargs):
        sk = (kwargs.get("ExpressionAttributeValues") or {}).get(":sk")
        return {"Items": [dict(r) for r in self.rows if sk is None or r.get("sk") == sk]}


def _d2_rows(name, statuses, ref="meridian-sirocco-v1"):
    return [{"pk": "MODEL", "sk": f"MODEL#{name}", "modelManifestName": name,
             "modelManifestVersion": str(v), "status": s, "decoderManifestRef": ref}
            for v, s in statuses.items()]


def _d2_not_found(op):
    from botocore.exceptions import ClientError  # noqa: PLC0415
    return ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "nf"}}, op)


class TestProvisionRefusesNonActiveModel:

    def _run(self, *, model, rows, data_source, allow_cloud, stubber_setup=None, dry_run=False):
        import vehicle_cert_provision as vcp  # noqa: PLC0415
        iot = _make_iot_client()
        stubber = Stubber(iot)
        if stubber_setup:
            stubber_setup(stubber)
        stubber.activate()
        capture = IotCallCapture(iot)
        vehicles = mock.MagicMock()
        vehicles.get_item.return_value = {"Item": {
            "vehicleId": _D2_VEHICLE_ID, "vin": _D2_VIN, "dataSource": data_source,
            "modelManifestName": model, "modelManifestVersion": "1"}}
        certs = mock.MagicMock()
        certs.get_item.return_value = {}
        sm = mock.MagicMock()
        sm.describe_secret.side_effect = _d2_not_found("DescribeSecret")
        ddb = _make_ddb_mock()
        issued = []

        def issue(item, manifest, on_minted, _checkpoint):
            issued.append(item)
            index._issue_vehicle_certificate(capture, ddb, item, manifest, on_minted=on_minted)

        model_db = mock.MagicMock()
        model_db.Table.return_value = _D2ModelTable(rows)
        outcome = None
        with mock.patch.object(index, "dynamodb", model_db), \
                mock.patch.dict(os.environ, {"MODEL_MANIFEST_TABLE_NAME": "test-model-manifest",
                                             "DEPLOYMENT_STAGE": "staging"}):
            try:
                outcome = vcp.provision_vehicle_certificate(
                    iot=capture, sm=sm, vehicles_table=vehicles, cert_table=certs,
                    stage="staging", vehicle_id=_D2_VEHICLE_ID, issue=issue,
                    load_model_manifest=index._load_model_manifest,
                    allow_cloud_telemetry=allow_cloud, dry_run=dry_run,
                    now=lambda: 1_800_000_000, log=lambda *a, **k: None)
            except Exception as exc:  # noqa: BLE001 - asserted on below
                outcome = exc
        return vcp, outcome, capture, vehicles, ddb, issued

    @pytest.mark.parametrize("statuses,status", [
        pytest.param({1: "RETIRED"}, "RETIRED", id="retired-only"),
        pytest.param({1: "DRAFT"}, "DRAFT", id="draft-only"),
    ])
    @pytest.mark.parametrize("data_source,allow_cloud", [
        pytest.param("vehicle-telemetry", False, id="onboard-require_decoder"),
        pytest.param("cloud-telemetry", True, id="cloud-telemetry-no-decoder"),
    ])
    def test_non_active_existing_model_refused_before_any_iot_call(
            self, statuses, status, data_source, allow_cloud):
        vcp, outcome, capture, vehicles, ddb, issued = self._run(
            model="CMS-FLEET-MODEL", rows=_d2_rows("CMS-FLEET-MODEL", statuses),
            data_source=data_source, allow_cloud=allow_cloud)
        assert isinstance(outcome, vcp.ProvisionError), (
            f"a car on a {status}-only model must be refused; got {outcome!r}")
        assert outcome.status == 409, outcome.status
        assert outcome.reason == "model_manifest_not_active", outcome.reason
        assert issued == []
        assert capture.sequence == [], capture.sequence
        vehicles.update_item.assert_not_called()
        ddb.Table.return_value.put_item.assert_not_called()

    def test_active_existing_model_passes_preflight(self):
        """Control: an ACTIVE model passes every preflight check (dry run, no writes)."""
        def setup(stubber):
            stubber.add_response("list_things", {"things": []})
            stubber.add_client_error("describe_thing", service_error_code="ResourceNotFoundException")

        vcp, outcome, capture, vehicles, _ddb, issued = self._run(
            model="MERIDIAN-SIROCCO", rows=_d2_rows("MERIDIAN-SIROCCO", {1: "RETIRED", 2: "ACTIVE"}),
            data_source="vehicle-telemetry", allow_cloud=False, stubber_setup=setup, dry_run=True)
        assert isinstance(outcome, dict), outcome
        assert outcome["vehicleId"] == _D2_VEHICLE_ID
        assert issued == []
        vehicles.update_item.assert_not_called()
