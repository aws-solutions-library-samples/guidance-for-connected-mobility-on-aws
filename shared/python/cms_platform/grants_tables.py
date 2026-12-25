# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Grant helpers for platform tables, IoT topics and platform events (spec 2026-12-17-platform-core-modules, D4,
D7 item 3, Design § 10 "Reads by modules").

Every statement names exact ARNs built from contract keys. No helper emits a ``*`` resource, ``table/*`` or an
``/index/*`` ARN: the reads these helpers serve go to the base tables by primary key or by a projected scan
(Design § 10), so no index ARN is needed. A module that needs an index asks for its own helper with the exact
index name.
"""
from __future__ import annotations

import re

from aws_cdk import ArnFormat, Stack
from aws_cdk import aws_iam as iam

from cms_platform.errors import PlatformContextError
from cms_platform.platform import CmsPlatform

# The event's source and detail type come from the contract's ``vehicleAttributes.changeEvent`` (spec Design § 10
# "Change events"); core's writer and this grant read the same two strings.
_EVENT_SOURCE = re.compile(r"^[a-z0-9]+([.-][a-z0-9]+)*$")
_EVENT_DETAIL_TYPE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


def vehicle_attributes_change_event(contract: dict) -> tuple[str, str]:
    """``(source, detailType)`` of the vehicle-attributes-changed event. Refuses a missing or non-literal value."""
    event = (contract.get("vehicleAttributes") or {}).get("changeEvent")
    if not isinstance(event, dict):
        raise PlatformContextError("contract vehicleAttributes.changeEvent is missing")
    source, detail_type = event.get("source"), event.get("detailType")
    if not isinstance(source, str) or not _EVENT_SOURCE.match(source):
        raise PlatformContextError(f"contract vehicleAttributes.changeEvent.source {source!r} is not a literal source")
    if not isinstance(detail_type, str) or not _EVENT_DETAIL_TYPE.match(detail_type):
        raise PlatformContextError(
            f"contract vehicleAttributes.changeEvent.detailType {detail_type!r} is not a literal detail type")
    return source, detail_type

# Join keys and primary keys a vehicle-attribute reader needs besides the catalogue's stored fields. DynamoDB
# requires the primary key attributes in a ``dynamodb:Attributes`` list: vehicles ``vehicleId``, fleets ``fleetId``,
# model manifest ``pk``/``sk``.
_ATTRIBUTE_JOIN_KEYS = ("vin", "vehicleId", "modelManifestName", "modelManifestVersion", "fleetId")
_ATTRIBUTE_TABLE_KEYS = ("pk", "sk")
# Catalogue ``personal`` value whose stored top-level field is returned only with include_owner_attributes=True.
_OWNER_PERSONAL = "about-owner"
# Catalogue ``stored.table`` -> contract key of that table.
_ATTRIBUTE_TABLES = {"vehicles": "tables/vehicles", "model": "tables/vehicle-models", "fleet": "tables/fleets"}

# Topic wildcards. Character classes, so test_cms_platform's line scan for quoted star literals stays meaningful for
# resource strings. ``_STAR`` is the one wildcard a pattern may hold (as a whole segment); ``_WILDCARD`` is refused.
_STAR = re.compile(r"[*]")
_WILDCARD = re.compile(r"[+#?]")

_READ_ACTIONS = ["dynamodb:BatchGetItem", "dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan"]


def _role_check(fn, helper: str) -> None:
    if getattr(fn, "role", None) is None:
        raise PlatformContextError(f"{helper} needs a function with an execution role")


def table_arn(scope, platform: CmsPlatform, key_name: str) -> str:
    """ARN of the table whose name is the runtime contract key ``key_name`` (a ``tables/*`` key)."""
    if not key_name.startswith("tables/"):
        raise PlatformContextError(f"{key_name!r} is not a tables/ contract key")
    return Stack.of(scope).format_arn(service="dynamodb", resource="table", resource_name=platform.key(key_name),
                                      arn_format=ArnFormat.SLASH_RESOURCE_NAME)


def _add(fn, statement: iam.PolicyStatement) -> iam.PolicyStatement:
    fn.add_to_role_policy(statement)
    return statement


def grant_read_vehicles(fn, platform: CmsPlatform) -> iam.PolicyStatement:
    """Read the vehicles table (full items). Prefer ``grant_read_vehicle_attributes`` where it is enough."""
    _role_check(fn, "grant_read_vehicles")
    return _add(fn, iam.PolicyStatement(actions=list(_READ_ACTIONS),
                                        resources=[table_arn(fn, platform, "tables/vehicles")]))


def grant_write_commands(fn, platform: CmsPlatform) -> iam.PolicyStatement:
    """Create and update command records in the commands table."""
    _role_check(fn, "grant_write_commands")
    return _add(fn, iam.PolicyStatement(actions=["dynamodb:PutItem", "dynamodb:UpdateItem"],
                                        resources=[table_arn(fn, platform, "tables/commands")]))


def grant_read_lks(fn, platform: CmsPlatform) -> iam.PolicyStatement:
    """Read the last-known-state tables: per-car state and the state templates."""
    _role_check(fn, "grant_read_lks")
    return _add(fn, iam.PolicyStatement(
        actions=["dynamodb:BatchGetItem", "dynamodb:GetItem", "dynamodb:Query"],
        resources=[table_arn(fn, platform, "tables/lks-vehicle-state"),
                   table_arn(fn, platform, "tables/state-templates")],
    ))


def check_topic_pattern(topic_pattern: object) -> str:
    """Refuse a topic pattern broader than one thing-name position of a known topic.

    The contract has no topic templates, so the rule is structural: the pattern is ``/``-separated segments, none
    empty; the first two segments are literal; a ``*`` is only ever a whole segment; the last segment is literal.
    ``+``, ``#`` and ``?`` are refused everywhere (MQTT wildcards and the IAM single-character wildcard). Also refused:
    a leading ``/`` and a reserved ``$aws`` topic. ``cms/fleetwise/vehicles/*/ota/offer`` passes; ``cms/*``,
    ``cms/fleetwise/*`` and ``cms/fleet*/x`` do not.
    """
    if not isinstance(topic_pattern, str) or not topic_pattern:
        raise PlatformContextError("topic pattern must be a non-empty string")
    if topic_pattern.startswith("/") or topic_pattern.startswith("$aws"):
        raise PlatformContextError(f"topic pattern {topic_pattern!r} may not start with / or $aws")
    segments = topic_pattern.split("/")
    if any(not segment for segment in segments):
        raise PlatformContextError(f"topic pattern {topic_pattern!r} has an empty segment")
    if _WILDCARD.search(topic_pattern):
        raise PlatformContextError(f"topic pattern {topic_pattern!r} has +, # or ?")
    for index, segment in enumerate(segments):
        if not _STAR.search(segment):
            continue
        if not _STAR.fullmatch(segment):
            raise PlatformContextError(f"topic pattern {topic_pattern!r} has * inside segment {segment!r}")
        if index < 2:
            raise PlatformContextError(f"topic pattern {topic_pattern!r} has * in its first two segments")
        if index == len(segments) - 1:
            raise PlatformContextError(f"topic pattern {topic_pattern!r} ends with a wildcard segment")
    return topic_pattern


def grant_publish_topic(fn, platform: CmsPlatform, topic_pattern: str) -> iam.PolicyStatement:
    """``iot:Publish`` on ``topic/<topic_pattern>``, with the pattern checked by ``check_topic_pattern``.

    D4's "no wildcard IAM" has one exception here: a ``*`` as a whole segment after two literal segments and before
    a literal last segment, which is the thing-name position of a vehicle topic.
    """
    _role_check(fn, "grant_publish_topic")
    check_topic_pattern(topic_pattern)
    arn = Stack.of(fn).format_arn(service="iot", resource="topic", resource_name=topic_pattern,
                                  arn_format=ArnFormat.SLASH_RESOURCE_NAME)
    return _add(fn, iam.PolicyStatement(actions=["iot:Publish"], resources=[arn]))


def grant_put_platform_event(fn, platform: CmsPlatform) -> iam.PolicyStatement:
    """``events:PutEvents`` on the default bus, for the vehicle-attributes-changed event only."""
    _role_check(fn, "grant_put_platform_event")
    source, detail_type = vehicle_attributes_change_event(platform.contract)
    arn = Stack.of(fn).format_arn(service="events", resource="event-bus", resource_name="default",
                                  arn_format=ArnFormat.SLASH_RESOURCE_NAME)
    return _add(fn, iam.PolicyStatement(
        actions=["events:PutEvents"], resources=[arn],
        conditions={"StringEquals": {"events:source": source, "events:detail-type": detail_type}},
    ))


def vehicle_attribute_names(contract: dict, *, include_owner_attributes: bool = False) -> list[str]:
    """Top-level item attributes a vehicle-attribute reader may project, sorted.

    The catalogue's stored fields (attributes and families) and each ``trimOverride`` container (``trims``), cut at
    the first ``.``, plus the join and primary keys. These are the top-level fields
    ``cms_platform_runtime.vehicle_attributes.resolve`` reads. A top-level field that holds any ``about-owner``
    attribute (``attributes``, ``inServiceDate``) is left out unless ``include_owner_attributes`` is true, even if a
    non-owner attribute is stored under the same field.
    """
    section = contract["vehicleAttributes"]
    names: set[str] = set()
    owner: set[str] = set()
    for spec in [*section["attributes"], *section.get("families", [])]:
        if spec["stored"]["table"] not in _ATTRIBUTE_TABLES:
            raise PlatformContextError(f"catalogue entry {spec['name']!r} names unknown table {spec['stored']['table']!r}")
        fields = [spec["stored"]["field"].split(".", 1)[0]]
        if spec.get("trimOverride"):
            fields.append(spec["trimOverride"].split(".", 1)[0])
        names.update(fields)
        if spec.get("personal") == _OWNER_PERSONAL:
            owner.update(fields)
    if not include_owner_attributes:
        names -= owner
    names.update(_ATTRIBUTE_JOIN_KEYS)
    names.update(_ATTRIBUTE_TABLE_KEYS)
    return sorted(names)


def check_owner_attribute_reader(platform: CmsPlatform, reader: object) -> str:
    """Refuse unless ``reader`` is listed in the contract's ``vehicleAttributes.ownerAttributeReaders`` (spec D12).

    The list is empty until a reader is reviewed (v0.7.0: the segments evaluator), so owner attributes can't be
    granted to any role before then. A synth aspect for statements written by hand lands with the first reader (G3).
    """
    allowed = platform.contract["vehicleAttributes"].get("ownerAttributeReaders", [])
    if not isinstance(allowed, list):
        # A string here would turn `in` into a substring test.
        raise PlatformContextError("vehicleAttributes.ownerAttributeReaders must be a list")
    if not isinstance(reader, str) or reader not in allowed:
        raise PlatformContextError(
            f"owner attributes need a reader listed in vehicleAttributes.ownerAttributeReaders; {reader!r} is not "
            f"(listed: {allowed})")
    module_id = reader.split("/", 1)[0]
    if module_id not in platform.contract.get("modules", {}):
        raise PlatformContextError(f"owner-attribute reader {reader!r} names an unknown module {module_id!r}")
    return reader


def grant_read_vehicle_attributes(fn, platform: CmsPlatform, *, include_owner_attributes: bool = False,
                                  reader: str | None = None) -> iam.PolicyStatement:
    """``GetItem``/``Query``/``Scan`` on the vehicles, model and fleet tables, projected to the catalogue's fields.

    ``include_owner_attributes=True`` needs ``reader``, a name listed in the contract's
    ``vehicleAttributes.ownerAttributeReaders`` (``check_owner_attribute_reader``); any other call is refused.

    ``Null dynamodb:Attributes = false`` refuses a request with no projection (which would read the whole item);
    ``StringEqualsIfExists dynamodb:Select`` is ``IfExists`` because ``GetItem`` has no ``Select``. A stream consumer
    still sees full images: that is a property of ``streams/vehicles``, not of this grant.
    """
    _role_check(fn, "grant_read_vehicle_attributes")
    if include_owner_attributes:
        check_owner_attribute_reader(platform, reader)
    names = vehicle_attribute_names(platform.contract, include_owner_attributes=include_owner_attributes)
    return _add(fn, iam.PolicyStatement(
        actions=["dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan"],
        resources=[table_arn(fn, platform, key) for key in _ATTRIBUTE_TABLES.values()],
        conditions={
            "ForAllValues:StringEquals": {"dynamodb:Attributes": names},
            "StringEqualsIfExists": {"dynamodb:Select": "SPECIFIC_ATTRIBUTES"},
            "Null": {"dynamodb:Attributes": "false"},
        },
    ))
