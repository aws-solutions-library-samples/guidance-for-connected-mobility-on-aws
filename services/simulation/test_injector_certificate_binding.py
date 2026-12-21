"""The historical data injector binds each certificate to one vehicle.

Spec 2026-10-01-cms-iot-device-policy-vin-binding § Design 2, review W19:
`make inject-everything` used to mint certificates attached non-exclusively,
with the broad `cms-device-policy`, and swallowed the attach error. It now goes
through the shared helper in main_api/iot_device_policy.py.

Spec 2026-10-03-cms-iot-key-delivery § D4, T2.5:
`_create_vehicle_certificates` now stores key material via
``vehicle_cert_store.store_material`` and writes no ``certificatePem`` or
``privateKey`` into the DynamoDB row. Tests verify the new row shape.
"""
import os
import sys
import types
from unittest import mock

import boto3
import pytest
from botocore.stub import ANY, Stubber

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import enhanced_historical_data_injector as inj  # noqa: E402

_VIN = "1MRDNTEST00000001"
_VID = "VEH-TEST-0001"
_CERT_ID = "c" * 64
_CERT_ARN = f"arn:aws:iot:us-west-2:123456789012:cert/{_CERT_ID}"
_SECRET_ARN = f"arn:aws:secretsmanager:us-west-2:123456789012:secret:cms/staging/vehicle-cert/{_VID}-ABCDEF"
_SCOPED = "CMS-Vehicle-IoT-Policy-Scoped"
_SIM = "CMS-Vehicle-IoT-Policy-Sim"
_MODEL = "MERIDIAN-AZIMUTH"  # SDV OTA D4: the thing type

# Plaintext fields that must NOT appear in any DynamoDB row written by the injector.
_PLAINTEXT_FIELDS = ("certificatePem", "privateKey", "pendingCertificatePem", "pendingPrivateKey")


def _iot():
    return boto3.client(
        "iot", region_name="us-west-2",
        aws_access_key_id="testing", aws_secret_access_key="testing",
    )


def _fake_sm():
    """Return a mock Secrets Manager client that records store_material calls."""
    sm = mock.MagicMock()
    ResourceExistsException = type("ResourceExistsException", (Exception,), {})
    sm.exceptions.ResourceExistsException = ResourceExistsException
    sm.create_secret.return_value = {"ARN": _SECRET_ARN}
    return sm


def _fake_self():
    table = mock.MagicMock()
    table.get_item.return_value = {}  # no existing row → proceed
    ddb = mock.MagicMock()
    ddb.Table.return_value = table
    return types.SimpleNamespace(
        region="us-west-2",
        table_names={"certificates": "cms-test-storage-vehicle-certificates"},
        dynamodb=ddb,
    ), table


def _queue_happy_path(stubber, *, post_write_things):
    stubber.add_response("describe_endpoint", {"endpointAddress": "example-ats.iot.us-west-2.amazonaws.com"})
    stubber.add_response(
        "list_things", {"things": []},
        {"attributeName": "vehicleId", "attributeValue": _VID},
    )
    stubber.add_response(
        "create_keys_and_certificate",
        {
            "certificateArn": _CERT_ARN, "certificateId": _CERT_ID,
            "certificatePem": "-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----",
            "keyPair": {"PublicKey": "PUB", "PrivateKey": "PRIV"},
        },
        {"setAsActive": True},
    )
    stubber.add_response("create_thing_type", {"thingTypeName": _MODEL})
    stubber.add_response(
        "describe_thing_type",
        {"thingTypeName": _MODEL, "thingTypeProperties": {"searchableAttributes": ["vehicleId"]},
         "thingTypeMetadata": {"deprecated": False}},
    )
    stubber.add_response(
        "create_thing", {"thingName": _VIN},
        {"thingName": _VIN, "thingTypeName": _MODEL,
         "attributePayload": {"attributes": {"vehicleId": _VID}}},
    )
    stubber.add_response(
        "list_things", {"things": post_write_things},
        {"attributeName": "vehicleId", "attributeValue": _VID},
    )


def _queue_policies_and_attach(stubber):
    """Scoped policy, exclusive bind, scoped attach, then the sim policy and its attach:
    the injector stores the key for its simulators, so it passes sim_clients=True
    (issue 2026-12-17-device-policy-sim-client-ids-any-cert)."""
    stubber.add_response(
        "create_policy",
        {"policyName": _SCOPED, "policyArn": f"arn:aws:iot:us-west-2:123456789012:policy/{_SCOPED}",
         "policyDocument": "{}", "policyVersionId": "1"},
    )
    stubber.add_response(
        "attach_thing_principal", {},
        {"thingName": _VIN, "principal": _CERT_ARN, "thingPrincipalType": "EXCLUSIVE_THING"},
    )
    stubber.add_response(
        "attach_principal_policy", {},
        {"policyName": _SCOPED, "principal": _CERT_ARN},
    )
    stubber.add_response(
        "create_policy",
        {"policyName": _SIM, "policyArn": f"arn:aws:iot:us-west-2:123456789012:policy/{_SIM}",
         "policyDocument": "{}", "policyVersionId": "1"},
        {"policyName": _SIM, "policyDocument": ANY},
    )
    stubber.add_response(
        "attach_principal_policy", {},
        {"policyName": _SIM, "principal": _CERT_ARN},
    )


def _run(stubber, iot, sm=None):
    fake, table = _fake_self()
    sm = sm or _fake_sm()
    clients = {"iot": iot, "secretsmanager": sm}

    def _client_factory(service, **_kw):
        return clients[service]

    with mock.patch.object(inj.boto3, "client", side_effect=_client_factory), \
         mock.patch.dict(os.environ, {"DEPLOYMENT_STAGE": "staging"}):
        stubber.activate()
        inj.EnhancedHistoricalDataInjector._create_vehicle_certificates(
            fake, [{"vehicleId": _VID, "vin": _VIN, "modelManifestName": _MODEL}]
        )
        stubber.deactivate()
    return table, sm


def test_injector_binds_exclusively_with_scoped_policy_and_vehicle_id():
    iot = _iot()
    stubber = Stubber(iot)
    _queue_happy_path(stubber, post_write_things=[{"thingName": _VIN}])
    _queue_policies_and_attach(stubber)
    table, sm = _run(stubber, iot)
    stubber.assert_no_pending_responses()
    table.put_item.assert_called_once()
    assert table.put_item.call_args.kwargs["Item"]["certificateArn"] == _CERT_ARN


def test_injector_row_has_no_plaintext_fields():
    """T2.5: DynamoDB row must carry no certificatePem/privateKey/pending* fields."""
    iot = _iot()
    stubber = Stubber(iot)
    _queue_happy_path(stubber, post_write_things=[{"thingName": _VIN}])
    _queue_policies_and_attach(stubber)
    table, sm = _run(stubber, iot)
    stubber.assert_no_pending_responses()
    table.put_item.assert_called_once()
    item = table.put_item.call_args.kwargs["Item"]
    for field in _PLAINTEXT_FIELDS:
        assert field not in item, (
            f"row must not carry plaintext field {field!r}; "
            "key material belongs in Secrets Manager"
        )


def test_injector_row_carries_cert_secret_arn_and_certificate_id():
    """T2.5: row must carry certSecretArn and certSecretCertificateId."""
    iot = _iot()
    stubber = Stubber(iot)
    _queue_happy_path(stubber, post_write_things=[{"thingName": _VIN}])
    _queue_policies_and_attach(stubber)
    table, sm = _run(stubber, iot)
    stubber.assert_no_pending_responses()
    table.put_item.assert_called_once()
    item = table.put_item.call_args.kwargs["Item"]
    assert "certSecretArn" in item, "row must carry certSecretArn"
    assert item["certSecretArn"] == _SECRET_ARN
    assert "certSecretCertificateId" in item, "row must carry certSecretCertificateId"
    assert item["certSecretCertificateId"] == _CERT_ID


def test_injector_refuses_duplicate_vehicle_id_before_minting():
    iot = _iot()
    stubber = Stubber(iot)
    stubber.add_response("describe_endpoint", {"endpointAddress": "example-ats.iot.us-west-2.amazonaws.com"})
    stubber.add_response(
        "list_things", {"things": [{"thingName": "1MRDNTEST00000002"}]},
        {"attributeName": "vehicleId", "attributeValue": _VID},
    )
    table, sm = _run(stubber, iot)
    stubber.assert_no_pending_responses()  # nothing minted after the refusal
    table.put_item.assert_not_called()
    sm.create_secret.assert_not_called()  # also no secret written


def test_injector_writes_no_cert_row_when_post_write_check_finds_a_duplicate():
    iot = _iot()
    stubber = Stubber(iot)
    _queue_happy_path(
        stubber, post_write_things=[{"thingName": _VIN}, {"thingName": "1MRDNTEST00000002"}],
    )
    stubber.add_response(
        "update_thing", {},
        {"thingName": _VIN, "attributePayload": {"attributes": {"vehicleId": ""}, "merge": True}},
    )
    table, sm = _run(stubber, iot)
    stubber.assert_no_pending_responses()
    table.put_item.assert_not_called()


def test_injector_source_no_longer_attaches_the_broad_policy():
    src = open(inj.__file__).read()
    assert "cms-device-policy" not in src
    assert "attach_policy(" not in src



# ---------------------------------------------------------------------------
# W6 failing tests (review g2-cycle1.md): idempotency on old-shape + pending* rows
# ---------------------------------------------------------------------------


def _run_with_existing_fullmock(existing_item: dict):
    """Run _create_vehicle_certificates with a fully-mocked IoT client.

    Using a full MagicMock (not a Stubber) so the function can proceed all the
    way to a mint attempt without hitting a StubResponseError.  The test then
    asserts that create_keys_and_certificate was never called (i.e., the
    idempotency check correctly stopped the flow).
    """
    iot_mock = mock.MagicMock()
    iot_mock.describe_endpoint.return_value = {
        "endpointAddress": "example-ats.iot.us-west-2.amazonaws.com",
    }
    # list_things must return a real dict so collect_pages can page correctly.
    iot_mock.list_things.return_value = {"things": [], "nextToken": None}
    iot_mock.create_keys_and_certificate.return_value = {
        "certificateId": _CERT_ID,
        "certificateArn": _CERT_ARN,
        "certificatePem": "-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----",
        "keyPair": {"PublicKey": "PUB", "PrivateKey": "PRIV"},
    }
    _ResourceAlreadyExists = type("ResourceAlreadyExistsException", (Exception,), {})
    iot_mock.exceptions.ResourceAlreadyExistsException = _ResourceAlreadyExists
    iot_mock.create_thing.return_value = {}
    iot_mock.get_policy.return_value = {"policyDocument": "{}"}
    iot_mock.list_policy_versions.return_value = {"policyVersions": []}

    table = mock.MagicMock()
    table.get_item.return_value = {"Item": existing_item}
    ddb = mock.MagicMock()
    ddb.Table.return_value = table
    fake = types.SimpleNamespace(
        region="us-west-2",
        table_names={"certificates": "cms-test-storage-vehicle-certificates"},
        dynamodb=ddb,
    )
    sm = _fake_sm()
    clients = {"iot": iot_mock, "secretsmanager": sm}

    def _client_factory(service, **_kw):
        return clients[service]

    with mock.patch.object(inj.boto3, "client", side_effect=_client_factory), \
         mock.patch.dict(os.environ, {"DEPLOYMENT_STAGE": "staging"}):
        inj.EnhancedHistoricalDataInjector._create_vehicle_certificates(
            fake, [{"vehicleId": _VID, "vin": _VIN, "modelManifestName": _MODEL}]
        )
    return table, sm, iot_mock


def test_injector_skips_old_shape_row():
    """W6: injector must skip any existing row, including old-shape rows without certSecretArn.

    Fails in the current code because the idempotency check only skips when
    certSecretArn is present; old-shape rows (no certSecretArn) trigger a fresh mint.
    After the W6 fix (skip any existing row) no mint is attempted.
    """
    old_shape_row = {
        "vehicleId": _VID,
        "certificateId": _CERT_ID,
        "certificateArn": _CERT_ARN,
        "certificatePem": "-----BEGIN CERTIFICATE-----\nOLD\n-----END CERTIFICATE-----",
        "privateKey": "-----BEGIN RSA PRIV" "ATE KEY-----\nOLD\n-----END RSA PRIV" "ATE KEY-----",
        # No certSecretArn — migration handles this shape
    }
    table, sm, iot_mock = _run_with_existing_fullmock(old_shape_row)
    iot_mock.create_keys_and_certificate.assert_not_called()
    sm.create_secret.assert_not_called()
    table.put_item.assert_not_called()


def test_injector_skips_pending_row():
    """W6: injector must skip rows carrying in-flight pending* fields.

    Fails in the current code: a pending* row (no certSecretArn) triggers a
    mint that replaces the in-flight ADP re-mint state.
    After the W6 fix the row is left untouched.
    """
    pending_row = {
        "vehicleId": _VID,
        "certificateId": _CERT_ID,
        "certificateArn": _CERT_ARN,
        "pendingCertificatePem": "-----BEGIN CERTIFICATE-----\nNEW\n-----END CERTIFICATE-----",
        "pendingPrivateKey": "-----BEGIN RSA PRIV" "ATE KEY-----\nNEW\n-----END RSA PRIV" "ATE KEY-----",
        # In-flight ADP re-mint: no certSecretArn yet
    }
    table, sm, iot_mock = _run_with_existing_fullmock(pending_row)
    iot_mock.create_keys_and_certificate.assert_not_called()
    sm.create_secret.assert_not_called()
    table.put_item.assert_not_called()


def test_injector_refuses_a_vehicle_without_a_valid_model_before_minting():
    """SDV OTA D4: no thing type, no certificate; nothing after describe_endpoint is called."""
    for model in (None, "MERIDIAN.AZIMUTH"):
        iot = _iot()
        stubber = Stubber(iot)
        stubber.add_response("describe_endpoint", {"endpointAddress": "example-ats.iot.us-west-2.amazonaws.com"})
        fake, table = _fake_self()
        with mock.patch.object(inj.boto3, "client", side_effect=lambda s, **_k: {"iot": iot, "secretsmanager": _fake_sm()}[s]), \
             mock.patch.dict(os.environ, {"DEPLOYMENT_STAGE": "staging"}):
            stubber.activate()
            inj.EnhancedHistoricalDataInjector._create_vehicle_certificates(
                fake, [{"vehicleId": _VID, "vin": _VIN, "modelManifestName": model}]
            )
            stubber.deactivate()
        stubber.assert_no_pending_responses()
        table.put_item.assert_not_called()
