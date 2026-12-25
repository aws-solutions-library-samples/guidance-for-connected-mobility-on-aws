#!/usr/bin/env python3
"""Synthetic dtc-history rows must carry a resolvable diagnostic ECU.

issues/2026-09-29-dtc-clear-fails-for-ecu-less-dtc-and-ui-reports-success/.

A row with no ``ecu`` cannot be cleared from the UI: the clear sends
``components: [<ecu>]`` and the vehicle validates that name. The old frontend
fallback substituted the literal ``'UNKNOWN'``, which no vehicle has, so the clear
failed with ``FAILED — Unknown components: ['UNKNOWN']``.

Measured on staging 2026-09-29: **179 of 179 ACTIVE rows carried no ``ecu``** — every
producer, not just the synthetic ones. These tests cover the synthetic writers this
repo owns, which is where the requirement can actually be enforced at write time.

The load-bearing property is not "``infer_ecu`` returns a string" but "it never
returns a name the vehicle cannot resolve", so the cases below assert membership in
the canonical set rather than specific strings alone.
"""
from __future__ import annotations

import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPTS, "..", ".."))

for _p in (_SCRIPTS, os.path.join(_REPO_ROOT, "services", "simulation")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from dtc_ecu import (  # noqa: E402
    VALID_ECU_NAMES,
    EcuRequired,
    infer_ecu,
    require_ecu,
)


class TestCanonicalSource:
    def test_valid_names_come_from_the_shared_vocabulary(self):
        """Not a fourth hardcoded copy — imported from ecu_vocabulary_map."""
        from ecu_vocabulary_map import ALL_SIDECAR_ECU_NAMES

        assert VALID_ECU_NAMES is ALL_SIDECAR_ECU_NAMES
        assert len(VALID_ECU_NAMES) == 9

    def test_every_prefix_maps_into_the_canonical_set(self):
        """A mapping value that is not a real address would fail at the vehicle."""
        import dtc_ecu

        for prefix, ecu in dtc_ecu._PREFIX_TO_ECU.items():
            assert ecu in VALID_ECU_NAMES, f"{prefix} -> {ecu} is not a real ECU"
        assert dtc_ecu._FALLBACK_ECU in VALID_ECU_NAMES


class TestInferEcu:
    @pytest.mark.parametrize(
        "code,expected",
        [
            ("B0001_FIRE", "ECU_BODY"),
            # P-prefix default is ECU_ENGINE (simulation_lambda._ECU_PREFIX_DEFAULT['P'] = 2).
            # P0420 has no override entry, so it resolves via the prefix default.
            ("P0420", "ECU_ENGINE"),
            ("C0035", "ECU_BRAKE"),
            ("U0100", "ECU_COMM"),
            ("b0001", "ECU_BODY"),  # case-insensitive
            # Code-level overrides from _CODE_OVERRIDE — these take precedence.
            ("P0700", "ECU_POWERTRAIN"),   # transmission override
            ("P0606", "ECU_PCM"),          # PCM processor override
            ("P0442", "ECU_EVAP"),         # EVAP override
        ],
    )
    def test_maps_the_code_prefix_to_the_owning_ecu(self, code, expected):
        assert infer_ecu(code) == expected

    @pytest.mark.parametrize(
        "code", ["", "X9999", "0420", "???", None, "  ", "\n"],
    )
    def test_never_returns_an_unresolvable_name(self, code):
        """The whole point: every input yields something the vehicle can clear."""
        got = infer_ecu(code)
        assert got != "UNKNOWN"
        assert got in VALID_ECU_NAMES

    def test_agrees_with_the_system_field_convention(self):
        """`system` and `ecu` must not disagree about the fault's domain.

        force_event._infer_system uses the same P/C/B/U prefix table, so a B-code
        row reading system=BODY must not carry a powertrain ECU.

        NOTE: P-prefix maps to POWERTRAIN system but ECU_ENGINE (ECU 2) by default —
        the ECU is the module that *handles* powertrain codes, which is the engine
        controller, not the powertrain control module (ECU_POWERTRAIN / ECU 3).
        """
        import force_event

        for code, system in [
            ("B0001_FIRE", "BODY"),
            ("P0420", "POWERTRAIN"),
            ("C0035", "CHASSIS"),
            ("U0100", "COMMUNICATION"),
        ]:
            assert force_event._infer_system(code) == system
            domain = infer_ecu(code)
            assert domain in VALID_ECU_NAMES
            # BODY/COMM name their domain directly; P and C map to the module that
            # answers for that domain on this platform.
            if system == "BODY":
                assert domain == "ECU_BODY"
            if system == "COMMUNICATION":
                assert domain == "ECU_COMM"


class TestRequireEcu:
    def test_passes_a_row_with_a_valid_ecu_through_unchanged(self):
        row = {"code": "P0420", "ecu": "ECU_POWERTRAIN"}
        assert require_ecu(row) is row

    @pytest.mark.parametrize(
        "bad",
        [
            {"code": "P0420"},                      # absent
            {"code": "P0420", "ecu": ""},           # empty
            {"code": "P0420", "ecu": "   "},        # whitespace
            {"code": "P0420", "ecu": "UNKNOWN"},    # the original defect's value
            {"code": "P0420", "ecu": "BODY"},       # a system name, not an address
            {"code": "P0420", "ecu": None},
            {"code": "P0420", "ecu": 7},
        ],
    )
    def test_raises_rather_than_silently_repairing(self, bad):
        """A writer that forgot the field must be fixed at the call site.

        Silently defaulting is how the omission spread across every writer in the
        repo without anyone noticing.
        """
        with pytest.raises(EcuRequired):
            require_ecu(bad)


class TestWritersSetTheField:
    """The synthetic writers this repo owns must set `ecu` before put_item."""

    def test_fire_direct_ddb_row_carries_a_resolvable_ecu(self):
        """_fire_direct_ddb (the backfill escape hatch) must set ecu before put_item.

        Now that _fire routes through PUT /faults (Lambda-side), the direct-DDB
        path is the escape hatch for backfills.  It must still set `ecu` so the
        resulting row can be cleared via the PATCH path.
        """
        import force_event

        event = {"event_id": "e1", "dtc_code": "B0001_FIRE", "severity_hint": "P0"}
        captured = {}

        class _Table:
            def put_item(self, Item):  # noqa: N803 - boto3 kwarg name
                captured.update(Item)

        class _Ddb:
            def Table(self, _name):  # noqa: N802 - boto3 method name
                return _Table()

        rc = force_event._fire_direct_ddb(_Ddb(), "VEH-TEST-1", event, {"vin": "V", "odometer": 1}, False)

        assert rc == 0
        assert captured["ecu"] == "ECU_BODY"
        assert captured["ecu"] in VALID_ECU_NAMES
        assert captured["system"] == "BODY"

    def test_fire_constructs_correct_faults_request(self):
        """_fire (the default path) calls /faults with the event_id, not a raw DTC.

        The endpoint handles ECU resolution server-side; the script's job is
        to pass the right event_id and surface any 400/409 verbatim (spec § D-2).
        """
        import force_event

        event = {"event_id": "maintenance.catalyst_efficiency_low", "dtc_code": "P0420", "severity_hint": "P1"}
        captured_payload = {}

        def _fake_invoke(**kwargs):
            import json as _json
            captured_payload["FunctionName"] = kwargs.get("FunctionName")
            evt = _json.loads(kwargs.get("Payload", b"{}"))
            captured_payload["event"] = evt
            # Simulate a 200 OK from the Lambda
            import io
            body = _json.dumps({"success": True, "appliesWithinSeconds": 40})
            return {
                "Payload": io.BytesIO(_json.dumps({"statusCode": 200, "body": body}).encode())
            }

        class _FakeLambdaClient:
            def invoke(self, **kwargs):
                return _fake_invoke(**kwargs)

        original_lambda_client = force_event._lambda_client
        force_event._lambda_client = lambda: _FakeLambdaClient()
        try:
            rc = force_event._fire(None, "VEH-TEST-1", event, {"vin": "V"}, False)
        finally:
            force_event._lambda_client = original_lambda_client

        assert rc == 0
        evt = captured_payload["event"]
        # The request body must use event_id, not dtc_code directly
        body = __import__("json").loads(evt["body"])
        assert body == {"maintenance_scenarios": ["maintenance.catalyst_efficiency_low"]}
        assert evt["httpMethod"] == "PUT"
        assert "/faults" in evt["path"]

    def test_fire_surfaces_non_200_response_verbatim(self, capsys):
        """_fire returns non-zero and prints the error body verbatim on 400/409.

        spec § D-2: "The 400/409 responses from /faults are surfaced verbatim —
        those messages are the validation operators need to see."
        """
        import force_event

        event = {"event_id": "maintenance.catalyst_efficiency_low", "dtc_code": "P0420", "severity_hint": "P1"}

        for status_code, error_body in [
            (409, {"error": "Campaign uds-dtc-polling-VEH-TEST-1 is not RUNNING"}),
            (400, {"error": "event_id not found in catalog: bad.event"}),
        ]:
            def _fake_invoke(status=status_code, body=error_body, **kwargs):
                import json as _json
                import io
                return {
                    "Payload": io.BytesIO(
                        _json.dumps({"statusCode": status, "body": _json.dumps(body)}).encode()
                    )
                }

            class _FakeLambdaClient:
                def __init__(self, s=status_code, b=error_body):
                    self._s = s
                    self._b = b

                def invoke(self, **kwargs):
                    import json as _json
                    import io
                    return {
                        "Payload": io.BytesIO(
                            _json.dumps({"statusCode": self._s, "body": _json.dumps(self._b)}).encode()
                        )
                    }

            original = force_event._lambda_client
            force_event._lambda_client = lambda c=_FakeLambdaClient(): c
            try:
                rc = force_event._fire(None, "VEH-TEST-1", event, None, False)
            finally:
                force_event._lambda_client = original

            assert rc != 0, f"expected non-zero exit for HTTP {status_code}"
            captured = capsys.readouterr()
            # The status code must appear in stderr
            assert str(status_code) in captured.err, (
                f"HTTP {status_code} not mentioned in stderr: {captured.err!r}"
            )
            # The error message from the body must appear verbatim
            assert list(error_body.values())[0] in captured.err, (
                f"Error body not surfaced verbatim in stderr: {captured.err!r}"
            )

    def test_fire_makes_no_dtc_history_write(self):
        """_fire (Lambda injection path) never writes to dtc-history.

        The dtc-history write is the Lambda's responsibility.  This test
        explicitly guards against the script accidentally writing a duplicate
        row — unlike passing ``ddb=None``, which would only raise
        ``AttributeError`` incidentally if a write were attempted.
        """
        import force_event

        event = {"event_id": "maintenance.catalyst_efficiency_low", "dtc_code": "P0420", "severity_hint": "P1"}

        class _ForbiddenDdb:
            """Any DDB access from _fire is a bug — raises explicitly."""
            def Table(self, name):
                raise AssertionError(
                    f"_fire must not access DDB (Table={name!r}).  "
                    "dtc-history writes are the Lambda's responsibility."
                )

        class _FakeLambdaClient:
            def invoke(self, **kwargs):
                import json as _json
                import io
                body = _json.dumps({"success": True, "appliesWithinSeconds": 40})
                return {
                    "Payload": io.BytesIO(
                        _json.dumps({"statusCode": 200, "body": body}).encode()
                    )
                }

        original = force_event._lambda_client
        force_event._lambda_client = lambda: _FakeLambdaClient()
        try:
            rc = force_event._fire(_ForbiddenDdb(), "VEH-TEST-1", event, None, False)
        finally:
            force_event._lambda_client = original

        assert rc == 0

    def test_seed_meridian_rows_all_carry_a_resolvable_ecu(self):
        """Every row produced by seed_meridian_owner_data._build_dtcs carries a valid ECU.

        A seed regression (missing or wrong ``ecu``) would otherwise report under
        ``test_fire_constructs_correct_faults_request``, a name about request
        construction, and only if the unrelated assertions above it passed first.
        """
        import seed_meridian_owner_data as seed

        rows = seed._build_dtcs(1_790_000_000_000)

        assert rows, "fixture produced no rows — the assertions below would be vacuous"
        for row in rows:
            assert row["ecu"] in VALID_ECU_NAMES, (
                f"{row['code']} -> {row.get('ecu')!r} is not a valid ECU name"
            )
            assert row["ecu"] != "UNKNOWN", (
                f"{row['code']} resolved to UNKNOWN — infer_ecu returned the legacy fallback"
            )
