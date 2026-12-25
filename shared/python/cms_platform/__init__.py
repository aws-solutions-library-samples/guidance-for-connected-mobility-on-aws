# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth-time (CDK) side of the shared platform contract (spec 2026-12-17-platform-core-modules, D7, interfaces.md).

Lambdas use ``cms_platform_runtime`` instead; this package imports aws-cdk-lib.
"""
from cms_platform.contract import SUPPORTED_CONTRACT_MAJOR, load_contract
from cms_platform.errors import PlatformContextError
from cms_platform.grants import grant_put_key
from cms_platform.grants_tables import (
    grant_publish_topic,
    grant_put_platform_event,
    grant_read_lks,
    check_owner_attribute_reader,
    grant_read_vehicle_attributes,
    vehicle_attributes_change_event,
    grant_read_vehicles,
    grant_write_commands,
)
from cms_platform.module import CmsModule
from cms_platform.platform import CONTEXT_MAX_AGE_SECONDS, CmsPlatform, context_file_path
from cms_platform.portal import CmsPortalModule, PortalScreen

__all__ = [
    "CONTEXT_MAX_AGE_SECONDS",
    "SUPPORTED_CONTRACT_MAJOR",
    "CmsModule",
    "CmsPlatform",
    "CmsPortalModule",
    "PlatformContextError",
    "PortalScreen",
    "context_file_path",
    "grant_publish_topic",
    "grant_put_key",
    "grant_put_platform_event",
    "grant_read_lks",
    "check_owner_attribute_reader",
    "grant_read_vehicle_attributes",
    "vehicle_attributes_change_event",
    "grant_read_vehicles",
    "grant_write_commands",
    "load_contract",
]
