# SPDX-License-Identifier: Apache-2.0
"""Deploy-time custom resource: a Kafka DENY ACL for the shared SCRAM user on ``ota-control``.

IAM governs the IAM-authenticated MSK clients only; the cluster also accepts SASL/SCRAM clients (the IoT
rules' shared user), and with no ACL MSK lets a SCRAM principal write, create and delete any topic. This
binding denies that user every operation on ``ota-control`` (LITERAL), so it cannot forge or replay control
records nor delete the compacted topic (S18, D30). Other topics and the cluster configuration are untouched.

The function connects with IAM SASL (``kafka-cluster:AlterCluster`` covers CreateAcls/DeleteAcls,
``DescribeCluster`` covers DescribeAcls). Create and Update create the binding (Kafka treats an existing
binding as created) and then read it back with ``describe_acls``; the deploy fails unless it is there.
Delete removes exactly that binding. Every Kafka error fails the resource.
"""
from __future__ import annotations

import os
from typing import Any, Callable

#: The SCRAM username of the shared IoT user: ``deployment/stacks/msk_stack.py:141``
#: (``secret_string_template='{"username": "iot-user"}'``). MSK names a SCRAM principal ``User:<username>``.
SCRAM_USERNAME = "iot-user"
SCRAM_PRINCIPAL = f"User:{SCRAM_USERNAME}"
#: ``ota_stack.CONTROL_TOPIC``.
CONTROL_TOPIC = "ota-control"
ACL_HOST = "*"
PHYSICAL_ID = "ota-control-scram-deny"


class _IAMTokenProvider:
    """Duck-typed ``sasl_oauth_token_provider`` (as ``services/ota/control_publisher.py``)."""

    def __init__(self, region: str) -> None:
        self._region = region

    def token(self) -> str:
        from aws_msk_iam_sasl_signer import MSKAuthTokenProvider  # noqa: PLC0415  (lazy)
        tok, _ = MSKAuthTokenProvider.generate_auth_token(self._region)
        return tok


def _default_admin(bootstrap: str, region: str) -> Any:
    from kafka.admin import KafkaAdminClient  # noqa: PLC0415  (lazy: tests inject a fake)
    return KafkaAdminClient(
        bootstrap_servers=bootstrap.split(","),
        security_protocol="SASL_SSL",
        sasl_mechanism="OAUTHBEARER",
        sasl_oauth_token_provider=_IAMTokenProvider(region),
        client_id="ota-kafka-acl",
        request_timeout_ms=30000,
    )


def deny_binding() -> Any:
    """``User:iot-user``, host ``*``, ALL, DENY, TOPIC ``ota-control`` LITERAL."""
    from kafka.admin import (ACL, ACLOperation, ACLPermissionType, ACLResourcePatternType,  # noqa: PLC0415
                             ResourcePattern, ResourceType)
    return ACL(principal=SCRAM_PRINCIPAL, host=ACL_HOST, operation=ACLOperation.ALL,
               permission_type=ACLPermissionType.DENY,
               resource_pattern=ResourcePattern(ResourceType.TOPIC, CONTROL_TOPIC,
                                                ACLResourcePatternType.LITERAL))


def deny_filter() -> Any:
    """A filter matching exactly :func:`deny_binding` (no ANY field)."""
    from kafka.admin import (ACLFilter, ACLOperation, ACLPermissionType, ACLResourcePatternType,  # noqa: PLC0415
                             ResourcePatternFilter, ResourceType)
    return ACLFilter(principal=SCRAM_PRINCIPAL, host=ACL_HOST, operation=ACLOperation.ALL,
                     permission_type=ACLPermissionType.DENY,
                     resource_pattern=ResourcePatternFilter(ResourceType.TOPIC, CONTROL_TOPIC,
                                                            ACLResourcePatternType.LITERAL))


def _is_error(err: Any) -> bool:
    """A kafka-python-ng error class or instance other than ``NoError`` (errno 0)."""
    return err is not None and getattr(err, "errno", None) != 0


def _same(acl: Any, want: Any) -> bool:
    return (acl.principal == want.principal and acl.host == want.host and acl.operation == want.operation
            and acl.permission_type == want.permission_type
            and acl.resource_pattern.resource_type == want.resource_pattern.resource_type
            and acl.resource_pattern.resource_name == want.resource_pattern.resource_name
            and acl.resource_pattern.pattern_type == want.resource_pattern.pattern_type)


def _create(admin: Any) -> None:
    want = deny_binding()
    result = admin.create_acls([want])
    if not isinstance(result, dict) or result.get("failed") or not result.get("succeeded"):
        raise RuntimeError(f"create_acls did not create the ota-control DENY binding: {result}")
    got = admin.describe_acls(deny_filter())
    acls, err = got if isinstance(got, tuple) else (got, None)
    if _is_error(err):
        raise RuntimeError(f"describe_acls failed: {err}")
    if not any(_same(a, want) for a in (acls or [])):
        raise RuntimeError(f"describe_acls does not show the ota-control DENY binding: {acls}")


def _delete(admin: Any) -> None:
    results = admin.delete_acls([deny_filter()])
    if not results:
        raise RuntimeError("delete_acls returned no result for the ota-control DENY filter")
    want = deny_binding()
    for _flt, matched, err in results:
        if _is_error(err):
            raise RuntimeError(f"delete_acls failed: {err}")
        for acl, acl_err in matched:
            if _is_error(acl_err) or not _same(acl, want):
                raise RuntimeError(f"delete_acls touched {acl} ({acl_err})")


def handler(event: dict, context: Any,
            admin_factory: Callable[[str, str], Any] | None = None) -> dict:
    """CloudFormation custom-resource ``onEvent`` (``cr.Provider``); raises on any failure."""
    bootstrap = event["ResourceProperties"]["BootstrapServers"]
    if not bootstrap:
        raise ValueError("BootstrapServers is required")
    admin = (admin_factory or _default_admin)(bootstrap, os.environ["AWS_REGION"])
    try:
        if event["RequestType"] == "Delete":
            _delete(admin)
        else:
            _create(admin)
    finally:
        admin.close()
    # Delete and Update must answer with the id CloudFormation holds: a Create cancelled by a rollback before it
    # answered leaves a CloudFormation-generated id, and a different id on Delete fails the rollback
    # (issue 2026-12-12-ota-stack-first-deploy-rollback). The constant is for Create only.
    if event["RequestType"] != "Create" and event.get("PhysicalResourceId"):
        return {"PhysicalResourceId": event["PhysicalResourceId"]}
    return {"PhysicalResourceId": PHYSICAL_ID}
