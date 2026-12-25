# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Run-time code shared by CMS and SDV Lambdas (spec 2026-12-17-platform-core-modules, Design § 5).

Standard library only. No CDK imports: Lambda bundles copy this package as is.
"""
from cms_platform_runtime.route_catalog import AmbiguousRoute, RouteOwner, check_unambiguous, owner_of
from cms_platform_runtime.vehicle_attributes import load_catalogue, resolve

__all__ = ["AmbiguousRoute", "RouteOwner", "check_unambiguous", "owner_of", "load_catalogue", "resolve"]
