# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""CDK Aspects shared by core and modules (spec 2026-12-17-platform-core-modules, Group 2)."""
from cms_platform.aspects.bucket_retain import BucketRetainAspect
from cms_platform.aspects.owner_attributes import OwnerAttributeGrantAspect

__all__ = ["BucketRetainAspect", "OwnerAttributeGrantAspect"]
