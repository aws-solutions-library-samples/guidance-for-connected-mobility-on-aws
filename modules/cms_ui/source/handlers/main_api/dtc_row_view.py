# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A ``dtc-history`` row as ``GET /api/v1/vehicles/{id}/dtcs`` returns it: a clearer role, never an identity.

Clear writers stamp who cleared a row: ``clearedBy`` (a console user's email, a script principal
``<IAM user>+<script>@script.cms.internal``, a bare script name, or ``operator``) and, on attested
clears, ``clearedAttestation.user_email``. The stored values stay as the audit record; the route
returned them to every fleet user who opened the car, and no screen shows them.

``public_dtc_row`` drops both and adds ``clearedByRole`` (``"script"`` or ``"operator"``), the rule
``fault_state_view.fault_setter_role`` applies to ``faultState.setBy``. The attestation keeps its
``text`` and ``timestamp_ms``. Issue 2026-11-12-console-api-identity-fields.
"""

import fault_state_view

_ATTESTATION_IDENTITY_KEYS = frozenset({"user_email"})


def public_dtc_row(row):
    """A copy of ``row`` without ``clearedBy`` or the attestation's ``user_email``.

    Adds ``clearedByRole`` when ``clearedBy`` names someone. Never mutates ``row``; a non-dict
    passes through unchanged.
    """
    if not isinstance(row, dict):
        return row
    public = {k: v for k, v in row.items() if k != "clearedBy"}
    role = fault_state_view.fault_setter_role(row.get("clearedBy"))
    if role is not None:
        public["clearedByRole"] = role
    attestation = row.get("clearedAttestation")
    if isinstance(attestation, dict):
        public["clearedAttestation"] = {
            k: v for k, v in attestation.items() if k not in _ATTESTATION_IDENTITY_KEYS
        }
    return public
