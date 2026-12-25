# SPDX-License-Identifier: Apache-2.0
"""OTA API (``/api/v1/ota/...``): catalog, bundles, SiL results, campaigns, rollout reads.

Module layout:
    api.py          route dispatch, Cognito group check, actor ``sub`` audit log
    transitions.py  bundle and campaign state transitions (conditional writes)
    approvals.py    two-person rule (S4, S16), content hash (D26 C2.1), SiL gate (S5)
    signing.py      manifest and wave-authorization signing triggers (S18, D27-D29)
    merkle.py       wave VIN Merkle root and proofs (D28 encoding)
"""
