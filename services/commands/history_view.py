# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A commands-table row as ``GET /api/commands/{vehicleId}`` returns it: an issuer role, never an identity.

``_send_sovd_command`` stores ``issuedBy`` (the caller's email claim: a person's email, a script
principal ``<IAM user>+<script>@script.cms.internal``, a bare agent name such as
``avx-quality-agent``, or ``operator``) and, for ``clear_dtcs`` and ``run_routine``, an
``attestation`` whose ``user_email`` the Lambda overwrites with the same claim. The vehicle's
response, stored under ``response``, can echo that attestation per component. The stored row
stays as the audit record; the history route returned it to every fleet user, DMS technician
and console session that read the car's commands, and no screen shows these fields.

``public_command_row`` copies the row without any ``issuedBy``/``issued_by``/``user_email``/
``clearedBy``/``cleared_by`` key at any depth, and adds ``issuedByRole`` (``"script"`` or
``"operator"``). The role rule is main_api ``fault_state_view.fault_setter_role``'s; a parity test
holds the two together. Issue 2026-11-12-console-api-identity-fields.
"""

_SCRIPT_PRINCIPAL_SUFFIX = "@script.cms.internal"

#: Keys that name a person or principal, dropped wherever they appear in a row.
IDENTITY_KEYS = frozenset({"issuedBy", "issued_by", "user_email", "clearedBy", "cleared_by"})


def issuer_role(issued_by):
    """``"script"`` or ``"operator"`` for a stored ``issuedBy``; ``None`` when absent."""
    if not isinstance(issued_by, str) or not issued_by.strip():
        return None
    value = issued_by.strip().lower()
    if value == "operator":
        # commands_lambda._extract_caller's fallback when a token has no email or username.
        return "operator"
    if value.endswith(_SCRIPT_PRINCIPAL_SUFFIX) or "@" not in value:
        return "script"
    return "operator"


def _without_identity(value):
    if isinstance(value, dict):
        return {k: _without_identity(v) for k, v in value.items() if k not in IDENTITY_KEYS}
    if isinstance(value, list):
        return [_without_identity(v) for v in value]
    return value


def public_command_row(row):
    """A copy of ``row`` with no identity key at any depth, plus ``issuedByRole`` when known.

    Never mutates ``row``; a non-dict passes through unchanged.
    """
    if not isinstance(row, dict):
        return row
    public = _without_identity(row)
    role = issuer_role(row.get("issuedBy"))
    if role is not None:
        public["issuedByRole"] = role
    return public
