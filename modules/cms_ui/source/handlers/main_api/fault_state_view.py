# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The vehicle row's ``faultState`` as the API returns it: a setter role, never an identity.

``faultState.setBy`` on a vehicle row is written by the simulation API's ``PUT /faults``
from the caller's email claim: a person's email for a console user, or
``<IAM user>+<script>@script.cms.internal`` for a script
(``deployment/scripts/script_principal.py``). Scripts that write the row directly use a
bare name (``pattern-sample-online``). The stored value stays as the audit record.

The vehicle list, detail and update responses returned the whole row, so that identity
reached every browser that opened the car. These helpers drop ``setBy`` and add
``setByRole`` (``"script"`` or ``"operator"``), the same rule as the simulation API's
``GET /faults`` (``services/simulation/lambda/simulation_lambda.py`` ``_fault_setter_role``).
Issue 2026-11-12-fleet-console-raw-labels.
"""

_SCRIPT_PRINCIPAL_SUFFIX = "@script.cms.internal"


def fault_setter_role(set_by):
    """``"script"`` or ``"operator"`` for a stored ``setBy``; ``None`` when absent."""
    if not isinstance(set_by, str) or not set_by.strip():
        return None
    value = set_by.strip().lower()
    if value == "operator":
        # The simulation API's own fallback when a caller has no email claim.
        return "operator"
    if value.endswith(_SCRIPT_PRINCIPAL_SUFFIX) or "@" not in value:
        return "script"
    return "operator"


def public_fault_state(fault_state):
    """A copy of ``fault_state`` without ``setBy``, with ``setByRole`` when known."""
    if not isinstance(fault_state, dict):
        return fault_state
    public = {k: v for k, v in fault_state.items() if k != "setBy"}
    role = fault_setter_role(fault_state.get("setBy"))
    if role is not None:
        public["setByRole"] = role
    return public


def redact_vehicle_fault_state(vehicle):
    """Replace ``vehicle['faultState']`` in place with its public form. Returns ``vehicle``."""
    if isinstance(vehicle, dict) and "faultState" in vehicle:
        vehicle["faultState"] = public_fault_state(vehicle["faultState"])
    return vehicle
