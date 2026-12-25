# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``cms_platform.aspects.BucketRetainAspect``.

Copied from CMS ``deployment/scripts/test_bucket_retain_aspect.py`` (spec 2026-12-17-platform-core-modules,
Group 2); only the import changed. Three cases: explicit name + DESTROY fails synth, explicit name + RETAIN passes,
auto-generated name is ignored.
"""
from __future__ import annotations

import unittest

import aws_cdk as cdk
from aws_cdk import aws_s3 as s3

from cms_platform.aspects import BucketRetainAspect


class BucketRetainAspectTest(unittest.TestCase):
    """Three-case truth table for ``BucketRetainAspect``."""

    def test_fails_synth_on_explicit_named_bucket_without_retain(self) -> None:
        app = cdk.App()
        stack = cdk.Stack(app, "TestStackBad")
        s3.Bucket(
            stack,
            "BadBucket",
            bucket_name="test-explicit-name-destroy",
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )
        cdk.Aspects.of(app).add(BucketRetainAspect())

        with self.assertRaises(RuntimeError) as cm:
            app.synth()

        msg = str(cm.exception)
        self.assertIn("BadBucket", msg, f"error must name the offending bucket; got: {msg!r}")
        self.assertIn("RETAIN", msg.upper())

    def test_passes_synth_on_explicit_named_bucket_with_retain(self) -> None:
        app = cdk.App()
        stack = cdk.Stack(app, "TestStackGood")
        s3.Bucket(
            stack,
            "GoodBucket",
            bucket_name="test-explicit-name-retain",
            removal_policy=cdk.RemovalPolicy.RETAIN,
        )
        cdk.Aspects.of(app).add(BucketRetainAspect())

        try:
            app.synth()
        except Exception as exc:  # pragma: no cover
            self.fail(f"Aspect must not raise on RETAIN-named bucket; got: {exc!r}")

    def test_ignores_buckets_without_explicit_name(self) -> None:
        app = cdk.App()
        stack = cdk.Stack(app, "TestStackAutogen")
        s3.Bucket(
            stack,
            "AutogenDestroyBucket",
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )
        cdk.Aspects.of(app).add(BucketRetainAspect())

        try:
            app.synth()
        except Exception as exc:  # pragma: no cover
            self.fail(
                "Aspect must ignore auto-generated-name buckets even when "
                f"removal_policy=DESTROY; got: {exc!r}"
            )
