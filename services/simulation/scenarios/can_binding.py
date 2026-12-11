# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""CAN binding: maps VSS FQN to DBC frame + signal and reads physical ranges.

``CanBinding`` is the only file that knows about CAN frame IDs and DBC signal
names.  Scenario files reference signals by VSS path; this class translates at
run-time.
"""
from __future__ import annotations

import json
import os
from typing import Optional

# ---------------------------------------------------------------------------
# Default paths (relative to this file → repo layout)
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_CAN_DIR = os.path.join(_HERE, "..", "can")
_DEFAULT_DBC = os.path.join(_CAN_DIR, "cms-fleet.dbc")
_DEFAULT_FQN = os.path.join(_CAN_DIR, "signal_fqn.json")


class CanBinding:
    """DBC + signal_fqn.json bridge.

    Parameters
    ----------
    dbc_path:
        Absolute path to the DBC file.  Defaults to
        ``services/simulation/can/cms-fleet.dbc``.
    fqn_path:
        Absolute path to ``signal_fqn.json`` (DBC signal name → VSS FQN).
        Defaults to ``services/simulation/can/signal_fqn.json``.
    """

    def __init__(
        self,
        dbc_path: Optional[str] = None,
        fqn_path: Optional[str] = None,
    ) -> None:
        import cantools  # type: ignore[import]

        dbc = dbc_path or _DEFAULT_DBC
        fqn = fqn_path or _DEFAULT_FQN

        db = cantools.database.load_file(dbc)

        with open(fqn, "r", encoding="utf-8") as fh:
            dbc_to_vss: dict[str, str] = json.load(fh)

        # Build the reverse map: VSS FQN → (frame_id, dbc_signal_name, min, max)
        self._fqn_to_frame: dict[str, tuple[int, str]] = {}
        self._fqn_to_range: dict[str, tuple[float, float]] = {}

        for msg in db.messages:
            for sig in msg.signals:
                vss_fqn = dbc_to_vss.get(sig.name)
                if vss_fqn is None:
                    continue
                self._fqn_to_frame[vss_fqn] = (msg.frame_id, sig.name)
                # sig.minimum / sig.maximum may be None for signals without
                # an explicit range in the DBC; fall back to float extremes.
                lo = float(sig.minimum) if sig.minimum is not None else float("-inf")
                hi = float(sig.maximum) if sig.maximum is not None else float("inf")
                self._fqn_to_range[vss_fqn] = (lo, hi)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def resolve(self, fqn: str) -> tuple[int, str]:
        """Return ``(frame_id, dbc_signal_name)`` for a VSS FQN.

        Raises ``KeyError`` if the FQN is unknown.
        """
        try:
            return self._fqn_to_frame[fqn]
        except KeyError:
            raise KeyError(f"Unknown FQN {fqn!r}") from None

    def ranges(self) -> dict[str, tuple[float, float]]:
        """Return ``{fqn: (minimum, maximum)}`` from the DBC physical ranges."""
        return dict(self._fqn_to_range)
