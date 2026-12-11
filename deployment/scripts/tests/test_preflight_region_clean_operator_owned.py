# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""preflight_region_clean.py: operator-owned buckets are not cross-region collisions.

The Device Farm IPA bucket is made out of band in the primary region and only
referenced by ui_stack.py, so a second-region deploy never creates it. The
exemption must stay that narrow: an unsuffixed CDK-owned name still blocks.
issues/2026-12-10-clean-deploy-sources-primary-stage-env/ (G15 finding 6).
"""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import preflight_region_clean as pre  # noqa: E402


def test_device_farm_ipa_bucket_is_operator_owned():
    assert pre._is_operator_owned("cms-staging-device-farm-ipa-123456789012")


def test_unsuffixed_cdk_style_names_are_not_exempt():
    for name in ("cms-staging-storage-invoices-123456789012",
                 "cms-staging-device-farm-ipa",
                 "cms-staging-device-farm-ipa-123456789012-extra",
                 "cms-staging-ui-frontend-123456789012"):
        assert not pre._is_operator_owned(name), name
