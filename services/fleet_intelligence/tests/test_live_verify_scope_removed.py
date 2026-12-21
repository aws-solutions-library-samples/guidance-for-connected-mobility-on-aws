# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Hermetic unit tests for live_verify_scope_removed.py.

Spec: ADP ``.kiro/specs/2026-09-30-cms-adp-convergence-stage1`` § F (task 7.3).

All tests are hermetic: dummy credentials, ``AWS_ENDPOINT_URL=http://127.0.0.1:1``,
no real network calls. The guard tests use real botocore clients with no Stubber
(an unqueued Stubber fails before the guard and would hide a missing guard).

Tests cover:
  * ``bodies_equal_except_computed`` — response comparison (scope=adp parity).
  * ``population_ok`` — per-vehicle key and VIN-shaped token detection.
  * ``check_fleet_rows`` — per-fleet row validation.
  * Guard: a write is refused in dry-run mode (process guard installed).
  * Cleanup: principal context manager calls admin_delete_user even when an
    exception is raised inside ``with``.
  * SIGTERM: the ``_Cleanup`` handler fires on SIGTERM, not just on explicit close.
"""
from __future__ import annotations

import importlib
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, call, patch

import pytest

# ---------------------------------------------------------------------------
# Path setup — the file lives in services/fleet_intelligence/tests/, which is
# already on sys.path from the conftest; we also need deployment/scripts/ for
# readonly_guard.
# ---------------------------------------------------------------------------
_REPO = Path(__file__).resolve().parents[3]
_SCRIPTS = _REPO / "deployment" / "scripts"
for _p in (str(_REPO), str(_SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import readonly_guard  # noqa: E402

# Import the module-under-test.  It lives next to this test file.
_MOD_PATH = Path(__file__).resolve().parent / "live_verify_scope_removed.py"
_SPEC = importlib.util.spec_from_file_location("live_verify_scope_removed", _MOD_PATH)
_lv_mod = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_lv_mod)  # type: ignore[union-attr]

bodies_equal_except_computed = _lv_mod.bodies_equal_except_computed
population_ok = _lv_mod.population_ok
check_fleet_rows = _lv_mod.check_fleet_rows
_Cleanup = _lv_mod._Cleanup
principal = _lv_mod.principal


# ---------------------------------------------------------------------------
# Autouse fixture: dummy credentials + closed local endpoint + guard cleanup
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    for k in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    yield
    readonly_guard._uninstall_process_guard_for_tests()
    import boto3 as _b3
    _b3.DEFAULT_SESSION = None


# ===========================================================================
# 1. bodies_equal_except_computed
# ===========================================================================

class TestBodiesEqualExceptComputed:
    """Response bodies that differ only in timestamp keys must compare equal."""

    def test_identical_bodies_equal(self):
        a = {"rows": [{"vehicleId": "V1", "fleetId": "f"}], "population": {"x": 1}}
        assert bodies_equal_except_computed(a, a) is True

    def test_only_computedAt_differs(self):
        a = {"computedAt": "2026-10-01T00:00:00Z", "rows": [{"vehicleId": "V1"}]}
        b = {"computedAt": "2026-10-01T01:00:00Z", "rows": [{"vehicleId": "V1"}]}
        assert bodies_equal_except_computed(a, b) is True

    def test_only_checkedAt_differs(self):
        a = {"checkedAt": "2026-10-01T00:00:00Z", "summary": {"totalVehicles": 100}}
        b = {"checkedAt": "2026-10-01T01:00:00Z", "summary": {"totalVehicles": 100}}
        assert bodies_equal_except_computed(a, b) is True

    def test_both_timestamps_differ(self):
        a = {"computedAt": "A", "checkedAt": "X", "rows": []}
        b = {"computedAt": "B", "checkedAt": "Y", "rows": []}
        assert bodies_equal_except_computed(a, b) is True

    def test_structural_difference_is_not_equal(self):
        """A difference outside timestamp keys must return False.

        Mutation: remove the ``_strip_timestamps`` call so raw dicts are
        compared → this test still passes (False == False). The real mutation
        is returning True regardless — ``return True`` → this test FAILS.
        APPLIED 2026-10-05, OBSERVED failing.
        """
        a = {"rows": [{"vehicleId": "V1"}], "computedAt": "2026-10-01T00:00:00Z"}
        b = {"rows": [{"vehicleId": "V2"}], "computedAt": "2026-10-01T01:00:00Z"}
        assert bodies_equal_except_computed(a, b) is False

    def test_extra_key_is_not_equal(self):
        a = {"rows": [], "computedAt": "t"}
        b = {"rows": [], "computedAt": "t2", "extra_key": "surprise"}
        assert bodies_equal_except_computed(a, b) is False

    def test_nested_computedAt_stripped(self):
        """computedAt inside a nested object is also stripped."""
        a = {"population": {"computedAt": "A", "summary": {"total": 10}}}
        b = {"population": {"computedAt": "B", "summary": {"total": 10}}}
        assert bodies_equal_except_computed(a, b) is True

    def test_nested_structural_difference(self):
        a = {"population": {"computedAt": "A", "summary": {"total": 10}}}
        b = {"population": {"computedAt": "B", "summary": {"total": 20}}}
        assert bodies_equal_except_computed(a, b) is False

    def test_empty_bodies_equal(self):
        assert bodies_equal_except_computed({}, {}) is True

    def test_reordered_rows_compare_equal(self):
        """W3: rows in different order must compare equal after vehicleId sort."""
        a = {"computedAt": "T1", "rows": [
            {"vehicleId": "V2", "cost": 100}, {"vehicleId": "V1", "cost": 200}
        ]}
        b = {"computedAt": "T2", "rows": [
            {"vehicleId": "V1", "cost": 200}, {"vehicleId": "V2", "cost": 100}
        ]}
        assert bodies_equal_except_computed(a, b) is True


# ===========================================================================
# 2. population_ok
# ===========================================================================

class TestPopulationOk:
    """population_ok rejects per-vehicle keys and VIN-shaped tokens."""

    _GOOD_POP: dict = {
        "computedAt": "2026-10-01T00:00:00Z",
        "windowMonths": 36,
        "horizonMonths": 36,
        "provenance": "derived",
        "assumptions": {"purchasePriceUsd": 60000, "straightLineLifeMonths": 120},
        "summary": {
            "totalVehicles": 4250,
            "sellRecommendedCount": 100,
            "sellSoonCount": 200,
            "healthyCount": 3800,
            "insufficientDataCount": 150,
            "avgMonthsToCrossover": 18.5,
        },
        "monthlyTrend": [{"yearMonth": "2026-01", "avgMaintenance": 250.0, "vehicleCount": 4200}],
        "cohorts": [
            {
                "model": "Azimuth", "modelYear": 2025, "vehicles": 1200,
                "sellRecommendedCount": 30, "sellSoonCount": 60,
                "healthyCount": 1100, "insufficientDataCount": 10,
                "avgMonthlyMaintenance": 240.0, "avgCostPerMile": 0.15,
            }
        ],
    }

    def test_clean_population_passes(self):
        ok, reason = population_ok(self._GOOD_POP)
        assert ok is True, f"expected pass, got: {reason}"

    def test_none_fails(self):
        ok, reason = population_ok(None)
        assert ok is False
        assert "None" in reason

    def test_vin_shaped_token_detected(self):
        """A 17-char alphanumeric token matching the VIN regex must be refused.

        S1: uses _VIN_RE.search on string values, whole-token boundary match.
        A value that is exactly 17 valid VIN characters must be caught.
        Mutation: remove the ``_VIN_RE.search`` check → this test FAILS.
        APPLIED 2026-10-05, OBSERVED failing.
        """
        pop = dict(self._GOOD_POP)
        pop["cohorts"] = [{"model": "MRD1234567890ABCD", "vehicles": 1}]  # exact 17-char VIN
        ok, reason = population_ok(pop)
        assert ok is False, "exact 17-char VIN-shaped model code must be refused"
        assert "VIN" in reason or "token" in reason.lower()

    def test_vehicle_id_key_rejected(self):
        """A ``vehicleId`` key at any depth must be refused.

        Mutation: remove the per-vehicle key check → this test FAILS.
        APPLIED 2026-10-05, OBSERVED failing.
        """
        pop = dict(self._GOOD_POP)
        pop["debug"] = {"vehicleId": "V1"}
        ok, reason = population_ok(pop)
        assert ok is False, "vehicleId key must be refused"
        assert "vehicleid" in reason.lower() or "vehicle" in reason.lower()

    def test_fleet_id_key_rejected(self):
        pop = dict(self._GOOD_POP)
        pop["cohorts"] = [dict(self._GOOD_POP["cohorts"][0], fleetId="flt-x")]
        ok, reason = population_ok(pop)
        assert ok is False, "fleetId key must be refused"

    def test_vin_in_nested_string_detected(self):
        """A VIN embedded in a nested string value must be caught (S1: exact 17-char)."""
        pop = dict(self._GOOD_POP)
        pop["summary"] = dict(self._GOOD_POP["summary"])
        pop["summary"]["note"] = "top vehicle MRD1234567890ABCD"  # 17-char VIN at end
        ok, reason = population_ok(pop)
        assert ok is False

    def test_eighteen_char_run_passes(self):
        """An 18-char alphanumeric run must NOT be detected as a VIN (S1 fix).

        With the old json.dumps + re.findall approach, the first 17 chars of an
        18-char string would be matched as a VIN.  The new _VIN_RE.search on
        string values requires whole-token boundaries, so 18-char runs pass.
        """
        pop = dict(self._GOOD_POP)
        pop["cohorts"] = [{"model": "MRD1234567890ABCD1", "vehicles": 1}]  # 18 chars
        ok, reason = population_ok(pop)
        assert ok is True, f"18-char run must not be refused as a VIN: {reason}"

    def test_short_alphanumeric_not_a_vin(self):
        """16-char alphanumeric token must NOT be treated as a VIN."""
        pop = dict(self._GOOD_POP)
        pop["cohorts"] = [{"model": "ABCDEFGH12345678", "vehicles": 1}]  # 16 chars
        ok, reason = population_ok(pop)
        assert ok is True, f"16-char model code must pass: {reason}"

    # ---- W2 probe tests ---------------------------------------------------

    def test_driver_email_key_refused(self):
        """W2 probe: driverEmail key must be refused (substring 'driver' in normalised key)."""
        pop = dict(self._GOOD_POP)
        pop["summary"] = dict(self._GOOD_POP["summary"])
        pop["summary"]["driverEmail"] = "a"
        ok, reason = population_ok(pop)
        assert ok is False, "key 'driverEmail' must be refused (contains 'driver')"

    def test_vehicle_ids_key_refused(self):
        """W2 probe: vehicleIds key must be refused (substring 'vehicleid' in normalised key)."""
        pop = dict(self._GOOD_POP)
        pop["vehicleIds"] = ["MRDN0000001000023"]
        ok, reason = population_ok(pop)
        assert ok is False, "key 'vehicleIds' must be refused (contains 'vehicleid')"

    def test_top_crossovers_key_refused(self):
        """W2 probe: topCrossovers key must be refused (exact match 'topcrossovers')."""
        pop = dict(self._GOOD_POP)
        pop["topCrossovers"] = [{"model": "x"}]
        ok, reason = population_ok(pop)
        assert ok is False, "key 'topCrossovers' must be refused (exact 'topcrossovers')"


# ===========================================================================
# 3. check_fleet_rows
# ===========================================================================

class TestCheckFleetRows:
    """Per-fleet row validation."""

    def test_valid_rows_pass(self):
        rows = [
            {"vehicleId": f"V{i}", "fleetId": "demo-rental-carshare"}
            for i in range(10)
        ]
        ok, reason = check_fleet_rows(rows, "demo-rental-carshare", 3000)
        assert ok is True, reason

    def test_empty_rows_fail(self):
        ok, reason = check_fleet_rows([], "demo-rental-carshare", 3000)
        assert ok is False
        assert "no rows" in reason.lower()

    def test_no_vehicle_id_fails(self):
        rows = [{"fleetId": "demo-rental-carshare"}]
        ok, reason = check_fleet_rows(rows, "demo-rental-carshare", 3000)
        assert ok is False
        assert "vehicleId" in reason or "no vehicle" in reason.lower()

    def test_over_manifest_count_fails(self):
        """More distinct vehicleIds than the manifest allows must fail.

        Mutation: change ``>`` to ``>=`` in the count check → a fleet at
        exactly the limit passes; this test still fails for count + 1.
        The real mutation is removing the check entirely → this test FAILS.
        APPLIED 2026-10-05, OBSERVED failing.
        """
        rows = [{"vehicleId": f"V{i}", "fleetId": "demo-city-public"} for i in range(151)]
        ok, reason = check_fleet_rows(rows, "demo-city-public", 150)
        assert ok is False
        assert "151" in reason or "> manifest" in reason.lower() or "distinct" in reason.lower()

    def test_at_manifest_count_passes(self):
        rows = [{"vehicleId": f"V{i}", "fleetId": "demo-city-public"} for i in range(150)]
        ok, reason = check_fleet_rows(rows, "demo-city-public", 150)
        assert ok is True, reason

    def test_wrong_fleet_id_in_row_fails(self):
        """A row whose fleetId differs from the requested fleet must fail.

        Mutation: remove the wrong-fleet check → rows from other fleets are
        silently accepted; this test FAILS. APPLIED 2026-10-05, OBSERVED failing.
        """
        rows = [
            {"vehicleId": "V1", "fleetId": "demo-city-public"},
            {"vehicleId": "V2", "fleetId": "demo-rental-carshare"},  # wrong fleet
        ]
        ok, reason = check_fleet_rows(rows, "demo-city-public", 150)
        assert ok is False
        assert "demo-rental-carshare" in reason or "different" in reason.lower()

    def test_rows_with_missing_fleet_id_fail(self):
        """W1: A row with no fleetId key must fail (fleetId narrowing broken)."""
        rows = [{"vehicleId": f"V{i}"} for i in range(5)]  # no fleetId key
        ok, reason = check_fleet_rows(rows, "demo-city-public", 150)
        assert ok is False, "rows without fleetId must fail (W1)"
        assert "missing" in reason.lower() or "none" in reason.lower() or "different" in reason.lower()

    def test_rows_with_empty_fleet_id_fail(self):
        """W1: A row with empty-string fleetId must fail (FI stamps '' on unscoped rows)."""
        rows = [{"vehicleId": f"V{i}", "fleetId": ""} for i in range(5)]
        ok, reason = check_fleet_rows(rows, "demo-city-public", 150)
        assert ok is False, "rows with empty fleetId must fail (W1)"

    def test_single_row_passes(self):
        rows = [{"vehicleId": "V1", "fleetId": "demo-field-service"}]
        ok, reason = check_fleet_rows(rows, "demo-field-service", 300)
        assert ok is True, reason


# ===========================================================================
# 4. Guard (real botocore clients, no Stubber) and main's account check
# ===========================================================================

def _guarded(service: str, *, apply: bool, usernames: set[str] | None = None):
    import boto3 as _b3

    sess = _b3.Session(region_name="us-west-2")
    _lv_mod.install_guard(sess, apply=apply, usernames=usernames if usernames is not None else set())
    return sess.client(service)


def _create(idp, username="livetest-fi-scope-a-1-abc@example.invalid"):
    return idp.admin_create_user(UserPoolId="us-west-2_FAKE", Username=username,
                                 MessageAction="SUPPRESS", UserAttributes=[])


class TestGuard:
    def test_dry_run_refuses_cognito_writes(self):
        with pytest.raises(RuntimeError, match="ReadOnlyViolation"):
            _create(_guarded("cognito-idp", apply=False))

    def test_apply_admits_only_this_runs_users(self):
        from botocore.exceptions import EndpointConnectionError

        mine = "livetest-fi-scope-a-1-abc@example.invalid"
        idp = _guarded("cognito-idp", apply=True, usernames={mine})
        with pytest.raises(RuntimeError, match="did not make"):
            _create(idp, "someone-else@example.com")
        with pytest.raises(RuntimeError, match="did not make"):
            idp.admin_delete_user(UserPoolId="p", Username="real-user@example.com")
        with pytest.raises(EndpointConnectionError):   # passed the guard
            _create(idp, mine)

    def test_apply_refuses_other_groups_and_auth(self):
        mine = "livetest-fi-scope-a-1-abc@example.invalid"
        idp = _guarded("cognito-idp", apply=True, usernames={mine})
        with pytest.raises(RuntimeError, match="group not allowed"):
            idp.admin_add_user_to_group(UserPoolId="p", Username=mine, GroupName="dealer-admin")
        with pytest.raises(RuntimeError, match="InitiateAuth"):
            idp.initiate_auth(ClientId="c", AuthFlow="USER_PASSWORD_AUTH",
                              AuthParameters={"USERNAME": "other@example.com", "PASSWORD": "x"})
        with pytest.raises(RuntimeError, match="ReadOnlyViolation"):
            idp.update_user_pool(UserPoolId="p")

    def test_apply_refuses_non_cognito_writes(self):
        ddb = _guarded("dynamodb", apply=True, usernames={"x"})
        with pytest.raises(RuntimeError, match="ReadOnlyViolation"):
            ddb.put_item(TableName="t", Item={"k": {"S": "v"}})


def _fake_session_factory(account="123456789012", made=None, sts_error=None):
    built: dict = {}  # service → last MagicMock built for it

    class _S:
        def __init__(self):
            self.events = MagicMock()

        def client(self, svc):
            c = MagicMock(name=svc)
            if svc == "sts":
                c.get_caller_identity.return_value = {"Account": account}
                if sts_error is not None:
                    c.get_caller_identity.side_effect = sts_error
            if svc == "cloudformation":
                c.describe_stacks.return_value = {"Stacks": [{"Outputs": [
                    {"OutputKey": "APIEndpoint", "OutputValue": "https://example.invalid/"},
                    {"OutputKey": "UserPoolId", "OutputValue": "pool"}]}]}
            if svc == "cognito-idp":
                c.list_user_pool_clients.return_value = {"UserPoolClients": [{"ClientId": "c"}]}
                c.describe_user_pool_client.return_value = {
                    "UserPoolClient": {"ExplicitAuthFlows": ["ALLOW_USER_PASSWORD_AUTH"]}}
            if made is not None:
                made.append(svc)
            built[svc] = c
            return c

    def factory(region, *, apply, usernames):
        return _S()

    factory.built = built
    return factory


class TestMain:
    def test_dry_run_installs_process_guard_and_exits_0(self, monkeypatch):
        monkeypatch.setattr(_lv_mod, "_session", _fake_session_factory())
        assert not readonly_guard.process_guard_installed()
        rc = _lv_mod.main(["--stage", "staging", "--account-id", "123456789012"])
        assert rc == 0
        assert readonly_guard.process_guard_installed()

    def test_account_mismatch_refused_in_dry_run(self, monkeypatch, capsys):
        factory = _fake_session_factory(account="987654321098")
        monkeypatch.setattr(_lv_mod, "_session", factory)
        rc = _lv_mod.main(["--stage", "staging", "--account-id", "123456789012"])
        assert rc == 2
        assert "not --account-id" in capsys.readouterr().err
        # W5/R6: cfn and idp must NOT have been called before the STS check
        factory.built["cloudformation"].describe_stacks.assert_not_called()
        factory.built["cognito-idp"].list_user_pool_clients.assert_not_called()

    def test_sts_failure_refused_before_any_other_call(self, monkeypatch, capsys):
        factory = _fake_session_factory(sts_error=RuntimeError("ExpiredToken"))
        monkeypatch.setattr(_lv_mod, "_session", factory)
        rc = _lv_mod.main(["--stage", "staging", "--account-id", "123456789012"])
        assert rc == 2 and "GetCallerIdentity failed (RuntimeError)" in capsys.readouterr().err
        factory.built["cloudformation"].describe_stacks.assert_not_called()

    def test_apply_needs_live_tests(self, monkeypatch):
        monkeypatch.delenv("LIVE_TESTS", raising=False)
        made: list[str] = []
        monkeypatch.setattr(_lv_mod, "_session", _fake_session_factory(made=made))
        assert _lv_mod.main(["--stage", "staging", "--account-id", "123456789012", "--apply"]) == 2
        assert made == []   # nothing built

    @pytest.mark.parametrize("argv", [["--stage", "prod", "--account-id", "123456789012"],
                                      ["--stage", "staging"],
                                      ["--stage", "staging", "--account-id", "12"]])
    def test_bad_args(self, argv):
        with pytest.raises(SystemExit):
            _lv_mod.main(argv)

    def test_mains_own_clients_are_guarded(self, monkeypatch):
        """main builds every client from a guarded session: each refuses a write."""
        made = []
        real = _lv_mod._session

        def recording(region, *, apply, usernames):
            sess = real(region, apply=apply, usernames=usernames)
            orig = sess.client

            def client(*a, **kw):
                c = orig(*a, **kw)
                made.append(c)
                return c

            sess.client = client
            return sess

        monkeypatch.setattr(_lv_mod, "_session", recording)
        monkeypatch.setenv("LIVE_TESTS", "1")
        # STS unreachable, after every client exists: refused, not a traceback
        assert _lv_mod.main(["--stage", "staging", "--account-id", "123456789012", "--apply"]) == 2
        services = {c.meta.service_model.service_name for c in made}
        assert services == {"sts", "cloudformation", "cognito-idp", "dynamodb"}
        for c in made:
            svc = c.meta.service_model.service_name
            with pytest.raises(RuntimeError, match="ReadOnlyViolation"):
                if svc == "dynamodb":
                    c.put_item(TableName="t", Item={"k": {"S": "v"}})
                elif svc == "cloudformation":
                    c.delete_stack(StackName="s")
                elif svc == "cognito-idp":
                    _create(c, "real-user@example.com")
                else:
                    c.decode_authorization_message(EncodedMessage="x")


class TestVehicleCounts:
    def test_counts_page_through_the_scan(self):
        ddb = MagicMock()
        ddb.scan.side_effect = lambda **kw: (
            {"Count": 5, "LastEvaluatedKey": {"k": 1}} if "ExclusiveStartKey" not in kw
            else {"Count": 2})
        counts = _lv_mod.vehicle_counts(ddb, "staging")
        assert set(counts) == set(_lv_mod._FLEET_SLUGS)
        assert all(v == 7 for v in counts.values())


# ===========================================================================
# 5. Cleanup: users are deleted on failure and on SIGTERM
# ===========================================================================

class TestCleanup:
    """``principal`` tracks the user before creating it; ``_Cleanup`` deletes it."""

    def _make_idp(self, *, create_ok: bool = True) -> tuple[MagicMock, list[str]]:
        deleted: list[str] = []
        idp = MagicMock(name="idp")
        if not create_ok:
            idp.admin_create_user.side_effect = Exception("CreateFailed")
        idp.initiate_auth.return_value = {"AuthenticationResult": {"IdToken": "fake-token"}}
        idp.admin_delete_user.side_effect = lambda UserPoolId, Username: deleted.append(Username)
        return idp, deleted

    def test_cleanup_deletes_on_normal_exit(self):
        idp, deleted = self._make_idp()
        c = _Cleanup(idp, "pool")
        c.track("user@example.invalid")
        c.close()
        assert "user@example.invalid" in deleted

    def test_user_deleted_when_body_raises(self):
        idp, deleted = self._make_idp()
        c = _Cleanup(idp, "pool")
        names: set[str] = set()
        with pytest.raises(ValueError):
            with principal(c, names, idp, "pool", "client-id", "test", ["platform-admin"], None):
                raise ValueError("forced error inside context")
        c.close()
        assert deleted and deleted[0] in names and "livetest-fi-scope-test" in deleted[0]

    def test_user_tracked_before_a_failing_create(self):
        """A create whose response is lost may still have created the user: delete it."""
        idp, deleted = self._make_idp(create_ok=False)
        c = _Cleanup(idp, "pool")
        names: set[str] = set()
        with pytest.raises(Exception, match="CreateFailed"):
            with principal(c, names, idp, "pool", "client-id", "t", ["platform-admin"], None):
                pass
        c.close()
        assert deleted and deleted[0] in names

    def test_cleanup_is_idempotent(self):
        idp, deleted = self._make_idp()
        c = _Cleanup(idp, "pool")
        c.track("u@example.invalid")
        c.close()
        c.close()
        assert deleted.count("u@example.invalid") == 1

    def test_sigterm_runs_cleanup_then_exits(self):
        idp, deleted = self._make_idp()
        c = _Cleanup(idp, "pool")
        c.track("sigterm-user@example.invalid")
        with pytest.raises(SystemExit):
            c._on_term(signal.SIGTERM, None)
        assert "sigterm-user@example.invalid" in deleted
        c.close()

    def test_close_restores_the_previous_handler(self):
        prev = signal.getsignal(signal.SIGTERM)
        idp, _ = self._make_idp()
        c = _Cleanup(idp, "pool")
        assert signal.getsignal(signal.SIGTERM) != prev
        c.close()
        assert signal.getsignal(signal.SIGTERM) == prev

    def test_cleanup_delete_failure_does_not_raise(self):
        idp = MagicMock(name="idp")
        idp.admin_delete_user.side_effect = Exception("DeleteFailed")
        c = _Cleanup(idp, "pool")
        c.track("x@example.invalid")
        c.close()


# ===========================================================================
# 6. Source-level structural checks (grep-level, fast to run)
# ===========================================================================

class TestSourceStructure:
    """Pin the presence of key constructs so a refactor cannot silently drop them."""

    def _src(self) -> str:
        return _MOD_PATH.read_text(encoding="utf-8")

    def test_file_is_not_a_test_module(self):
        """The operator script must NOT start with ``test_`` so pytest skips it."""
        assert _MOD_PATH.name == "live_verify_scope_removed.py", (
            "operator script must not be named test_* — pytest would collect it"
        )

    def test_install_process_guard_present(self):
        """Source must call install_process_guard() for dry-run.

        Mutation: remove the call → dry-run has no guard; source test catches it
        before the runtime test even runs.
        """
        assert "install_process_guard" in self._src()

    def test_sigterm_handler_registered(self):
        """Source must wire a SIGTERM handler for SIGTERM-safe cleanup."""
        assert "signal.SIGTERM" in self._src() or "SIGTERM" in self._src()

    def test_live_tests_env_check_present(self):
        """The LIVE_TESTS=1 guard must be present for --apply mode."""
        assert "LIVE_TESTS" in self._src()

    def test_tokens_not_printed(self):
        """Tokens and passwords must never be printed directly.

        Check that neither ``tok_admin`` nor ``tok_op`` nor ``password`` appear
        in a ``print()`` call (they're used as Auth headers, not logged).
        This is a grep-level heuristic; the full proof is in the runtime test.
        """
        src = self._src()
        for forbidden in ("print(tok_admin", "print(tok_op", "print(password"):
            assert forbidden not in src, (
                f"source must not print tokens or passwords: found {forbidden!r}"
            )

    def test_admin_create_user_called(self):
        """Source must call AdminCreateUser to create ephemeral users."""
        assert "admin_create_user" in self._src()

    def test_admin_delete_user_called(self):
        """Source must call AdminDeleteUser to clean up ephemeral users.

        Mutation: remove admin_delete_user → the cleanup never fires;
        this source check catches it without running the full apply path.
        APPLIED 2026-10-05, OBSERVED failing.
        """
        assert "admin_delete_user" in self._src()



# ===========================================================================
# 7. _apply wiring (C1): token routing, parity checks, population equality
# ===========================================================================

class FakeIdp:
    """Records each user's attributes and groups; ``initiate_auth`` returns a token derived
    from the USERNAME it was issued for, so a test can tie every call to an identity."""

    def __init__(self):
        self.attrs: dict[str, dict] = {}
        self.groups: dict[str, set] = {}

    def list_user_pool_clients(self, **_kw):
        return {"UserPoolClients": [{"ClientId": "test-client"}]}

    def describe_user_pool_client(self, **_kw):
        return {"UserPoolClient": {"ExplicitAuthFlows": ["ALLOW_USER_PASSWORD_AUTH"]}}

    def admin_create_user(self, *, Username, UserAttributes, **_kw):
        self.attrs[Username] = {a["Name"]: a["Value"] for a in UserAttributes}
        self.groups[Username] = set()

    def admin_set_user_password(self, **_kw):
        pass

    def admin_add_user_to_group(self, *, Username, GroupName, **_kw):
        self.groups[Username].add(GroupName)

    def initiate_auth(self, *, AuthParameters, **_kw):
        return {"AuthenticationResult": {"IdToken": "tok::" + AuthParameters["USERNAME"]}}

    def admin_delete_user(self, **_kw):
        pass

    def who(self, token: str) -> tuple[frozenset, "str | None"]:
        user = token.split("::", 1)[1]
        return frozenset(self.groups[user]), self.attrs[user].get("custom:fleetIds")


ADMIN = (frozenset({"platform-admin"}), None)
OPERATOR = (frozenset({"fleet-operator"}), ",".join(sorted(_lv_mod._FLEET_SLUGS)))


def _make_cfn_for_apply():
    cfn = MagicMock(name="cfn")
    cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "APIEndpoint", "OutputValue": "https://example.invalid/"},
        {"OutputKey": "UserPoolId", "OutputValue": "<user-pool-id>"},
    ]}]}
    return cfn


def _correct_bodies_fn():
    """bodies_fn(path, who, query) whose responses satisfy every check in _apply; *who* is
    the identity (groups, custom:fleetIds) behind the call's token."""
    slugs = sorted(_lv_mod._FLEET_SLUGS.keys())
    pop = {"computedAt": "P", "windowMonths": 36,
           "summary": {"totalVehicles": 4250, "windowMonths": 36}}
    portal = {
        "computedAt": "T0",  # same for plain and scoped: no retry
        "rows": [{"vehicleId": f"PORTAL-{s}", "fleetId": s} for s in slugs],
        "population": pop,
    }
    fleet = {
        s: {"computedAt": "T0",
            "rows": [{"vehicleId": f"{s}-V{i}", "fleetId": s} for i in range(3)],
            "population": pop}
        for s in slugs
    }

    def fn(path, who, query):
        slug = (query or {}).get("fleetId")
        return portal if slug is None else fleet[slug]

    return fn


class TestApplyWiring:
    """C1: _apply token routing, parity checks, and population equality."""

    def _run(self, monkeypatch, bodies_fn, *, counts=None):
        """Call _apply with fake dependencies. Returns (rc, calls); each call is
        (path, identity behind its token, query)."""
        calls: list[tuple[str, tuple, dict]] = []
        idp = FakeIdp()

        class FakeCms:
            def get(self, path, token, query=None):
                q = query or {}
                who = idp.who(token)
                calls.append((path, who, q))
                return 200, dict(bodies_fn(path, who, q))

        monkeypatch.setattr(_lv_mod, "DeployedCms", lambda base: FakeCms())
        monkeypatch.setattr(_lv_mod, "vehicle_counts",
                            lambda ddb, stage: dict(counts or _lv_mod._FLEET_SLUGS))
        rc = _lv_mod._apply("staging", _make_cfn_for_apply(), idp, MagicMock(name="ddb"), set())
        return rc, calls

    @staticmethod
    def _fails(out: str) -> list[str]:
        return [ln.split("] ", 1)[1].split(":", 1)[0] for ln in out.splitlines() if "[FAIL] " in ln]

    def test_correct_bodies_exit_0_and_call_pattern(self, monkeypatch):
        """(a)+(d): all-correct bodies → exit 0; exactly 2 admin + 8 op calls,
        each slug once with and once without scope=adp.

        Catches R3: with R3, all 8 per-fleet calls use tok-admin → 0 op calls
        → assertion fails.
        """
        rc, calls = self._run(monkeypatch, _correct_bodies_fn())
        assert rc == 0, "all-correct bodies must give exit 0"
        # every call is made by exactly one of the two intended identities
        assert {w for _, w, _ in calls} == {ADMIN, OPERATOR}
        assert all((w == ADMIN) == ("fleetId" not in q) for _, w, q in calls)

        admin_q = [q for _, w, q in calls if w == ADMIN]
        op_q = [q for _, w, q in calls if w == OPERATOR]
        assert len(admin_q) == 2, f"expected 2 portal calls with tok-admin, got {len(admin_q)}"
        assert len(op_q) == 8, f"expected 8 per-fleet calls with tok-op, got {len(op_q)}"
        for slug in _lv_mod._FLEET_SLUGS:
            slug_calls = [q for q in op_q if q.get("fleetId") == slug]
            assert len(slug_calls) == 2, f"{slug}: expected 2 op calls, got {len(slug_calls)}"
            scoped = [q for q in slug_calls if "scope" in q]
            plain = [q for q in slug_calls if "scope" not in q]
            assert len(scoped) == 1 and len(plain) == 1, (
                f"{slug}: expected 1 scoped + 1 plain op call"
            )

    def test_portal_scoped_rows_differ_fails_1c(self, monkeypatch, capsys):
        """(b): portal scoped body with different rows → check 1c FAIL, exit 1.

        Catches R5: with R5 bodies_equal_except_computed(body_plain, body_plain)
        → always True even when scoped differs → 1c passes → rc = 0
        → assertion fails.
        """
        correct = _correct_bodies_fn()

        def bodies(path, who, query):
            body = dict(correct(path, who, query))
            if who == ADMIN and (query or {}).get("scope") == "adp":
                body["rows"] = []  # scoped body has different rows
            return body

        rc, _ = self._run(monkeypatch, bodies)
        assert rc == 1, "portal scoped body with different rows must cause FAIL (1c)"
        out = capsys.readouterr().out
        assert self._fails(out) == ["1c-bodies-equal"]
        assert "differ at 'rows'" in out

    def test_op_population_differs_from_admin_fails_4b(self, monkeypatch, capsys):
        """(c): operator population differs from admin → check 4b FAIL, exit 1.

        Catches R4: with R4 pop_op = pop_admin always → 4b compares admin pop
        with itself → True even when op returns different data → rc = 0
        → assertion fails.
        """
        correct = _correct_bodies_fn()

        def bodies(path, who, query):
            body = dict(correct(path, who, query))
            if who == OPERATOR:
                body["population"] = {
                    "computedAt": "X", "summary": {"totalVehicles": 9999}}
            return body

        rc, _ = self._run(monkeypatch, bodies)
        assert rc == 1, "op population differing from admin must cause FAIL (4b)"
        out = capsys.readouterr().out
        assert self._fails(out) == ["4b-pop-equal"]
        assert "differ; population.computedAt differs" in out


    # W6: one broken input per case; exactly that check fails
    _SLUG = "demo-city-public"

    @staticmethod
    def _break(case):
        correct = _correct_bodies_fn()
        slug = TestApplyWiring._SLUG

        def bodies(path, who, query):
            q = query or {}
            body = {**correct(path, who, q)}
            portal = q.get("fleetId") is None
            if case == "portal_missing_slug" and portal:
                body["rows"] = [r for r in body["rows"] if r["fleetId"] != slug]
            elif case == "admin_pop_none" and portal:
                body["population"] = None
            elif case == "admin_pop_vehicle_ids" and portal:
                body["population"] = {**body["population"], "vehicleIds": ["VEH-1"]}
            elif case == "op_pop_none" and not portal:
                body["population"] = None
            elif case == "fleet_foreign_row" and q.get("fleetId") == slug:
                body["rows"] = body["rows"] + [{"vehicleId": "X-1", "fleetId": "other-fleet"}]
            elif case == "fleet_over_manifest" and q.get("fleetId") == slug:
                n = _lv_mod._FLEET_SLUGS[slug] + 1
                body["rows"] = [{"vehicleId": f"{slug}-V{i}", "fleetId": slug} for i in range(n)]
            return body
        return bodies

    @pytest.mark.parametrize("case,expected", [
        ("portal_missing_slug", ["1d-portal-rows-have-demo-fleets"]),
        ("admin_pop_none", ["2a-population-non-null", "2b-population-no-per-vehicle-data", "4b-pop-equal"]),
        ("admin_pop_vehicle_ids", ["2b-population-no-per-vehicle-data", "4b-pop-equal"]),
        ("op_pop_none", ["4a-pop-op-non-null", "4b-pop-equal"]),
        ("fleet_foreign_row", ["3-demo-city-public-rows"]),
        ("fleet_over_manifest", ["3-demo-city-public-rows"]),
    ])
    def test_each_check_is_wired(self, monkeypatch, capsys, case, expected):
        rc, _ = self._run(monkeypatch, self._break(case))
        assert rc == 1
        assert self._fails(capsys.readouterr().out) == expected

    def test_vehicle_count_off_by_one_fails_check_5(self, monkeypatch, capsys):
        counts = dict(_lv_mod._FLEET_SLUGS)
        counts[self._SLUG] -= 1
        rc, _ = self._run(monkeypatch, _correct_bodies_fn(), counts=counts)
        assert rc == 1
        assert self._fails(capsys.readouterr().out) == [f"5-{self._SLUG}-vehicles"]

    def test_operator_principal_is_a_fleet_operator_with_the_four_slugs(self, monkeypatch):
        """C2: the per-fleet calls run as a fleet-operator scoped to exactly the demo slugs,
        never as a cross-fleet group (FI lets platform-admin through for any fleetId)."""
        _rc, calls = self._run(monkeypatch, _correct_bodies_fn())
        per_fleet = {w for _, w, q in calls if "fleetId" in q}
        portal = {w for _, w, q in calls if "fleetId" not in q}
        assert per_fleet == {OPERATOR} and portal == {ADMIN}

    def _moving(self, *, rows_differ: bool, where: str = "both"):
        """Scoped bodies always carry another computedAt (the cache moves on every pair) and
        their rows come back reversed; optionally one row's data differs too."""
        correct = _correct_bodies_fn()
        n = [0]

        def bodies(path, who, query):
            body = dict(correct(path, who, query))
            portal = (query or {}).get("fleetId") is None
            if (query or {}).get("scope") == "adp" and where in ("both", "portal" if portal else "fleet"):
                n[0] += 1
                body["computedAt"] = f"T{n[0]}"
                rows = [dict(r) for r in reversed(body["rows"])]
                if rows_differ:
                    rows[0]["fleetId"] = rows[0]["fleetId"] + "-x"
                body["rows"] = rows
            return body
        return bodies

    def test_moved_snapshot_is_still_compared_and_passes_when_equal(self, monkeypatch):
        rc, calls = self._run(monkeypatch, self._moving(rows_differ=False))
        assert rc == 0
        assert len(calls) == 2 * 3 + 8 * 3          # every pair retried three times

    @pytest.mark.parametrize("where", ["portal", "fleet"])
    def test_moved_snapshot_with_different_rows_fails(self, monkeypatch, capsys, where):
        rc, _ = self._run(monkeypatch, self._moving(rows_differ=True, where=where))
        assert rc == 1
        out = capsys.readouterr().out
        fails = [ln.split("] ", 1)[1].split(":", 1)[0] for ln in out.splitlines() if "[FAIL] " in ln]
        if where == "portal":
            assert fails == ["1c-bodies-equal"], fails
        else:
            assert fails and all(f.startswith("3-") and f.endswith("-scope-equal") for f in fails), fails


# ===========================================================================
# 8. _parity_pair retry logic (W3)
# ===========================================================================

class TestParityPair:
    """_parity_pair retries when computedAt values differ between the two calls."""

    def _make_cms(self, responses):
        """Fake DeployedCms that yields (status, body) pairs from *responses*."""
        it = iter(responses)

        class FakeCms:
            def get(self, path, token, query=None):
                return next(it)

        return FakeCms()

    def test_same_computedat_no_retry(self):
        """First pair has matching computedAt → no retry, snapshot_moved=False."""
        bodies = [
            (200, {"computedAt": "T1", "rows": []}),
            (200, {"computedAt": "T1", "rows": []}),
        ]
        s1, b1, s2, b2, moved = _lv_mod._parity_pair(
            self._make_cms(bodies), "/p", "tok", None, {"scope": "adp"}
        )
        assert not moved

    def test_different_computedat_triggers_retry(self):
        """First pair has different computedAt → retries; second pair matches."""
        # Attempt 1: different timestamps
        # Attempt 2: same timestamp
        bodies = [
            (200, {"computedAt": "T1", "rows": []}),   # attempt 1, call 1
            (200, {"computedAt": "T2", "rows": []}),   # attempt 1, call 2 — mismatch
            (200, {"computedAt": "T3", "rows": []}),   # attempt 2, call 1
            (200, {"computedAt": "T3", "rows": []}),   # attempt 2, call 2 — match
        ]
        s1, b1, s2, b2, moved = _lv_mod._parity_pair(
            self._make_cms(bodies), "/p", "tok", None, {"scope": "adp"}, max_retries=3
        )
        assert not moved, "second attempt should find a same-snapshot pair"
        assert b1["computedAt"] == b2["computedAt"] == "T3"

    def test_snapshot_moved_when_all_retries_fail(self):
        """If no same-snapshot pair found in max_retries → snapshot_moved=True."""
        bodies = [
            (200, {"computedAt": f"T{i}", "rows": []})
            for i in range(6)  # 3 attempts × 2 calls = 6; each pair differs
        ]
        _, _, _, _, moved = _lv_mod._parity_pair(
            self._make_cms(bodies), "/p", "tok", None, {"scope": "adp"}, max_retries=3
        )
        assert moved, "should report snapshot_moved when all retries fail"


# ===========================================================================
# 9. Comparison and population details (cycle 2 S7, S11)
# ===========================================================================

def test_float_sums_in_another_order_compare_equal():
    a = {"computedAt": "T1", "trend": [{"avgMaintenance": 0.1 + 0.2 + 0.3}]}
    b = {"computedAt": "T2", "trend": [{"avgMaintenance": 0.3 + 0.2 + 0.1}]}
    assert a["trend"][0]["avgMaintenance"] != b["trend"][0]["avgMaintenance"]
    assert _lv_mod.bodies_equal_except_computed(a, b)
    c = {"computedAt": "T2", "trend": [{"avgMaintenance": 0.61}]}
    assert not _lv_mod.bodies_equal_except_computed(a, c)
    assert _lv_mod.first_difference(a, c) == "trend"
    assert not _lv_mod.bodies_equal_except_computed({"n": 1.0}, {"n": "1.0"})


def test_snapshot_key_includes_population_computed_at():
    assert _lv_mod._snapshot({"computedAt": "T", "population": {"computedAt": "P1"}}) != \
        _lv_mod._snapshot({"computedAt": "T", "population": {"computedAt": "P2"}})
    assert _lv_mod._snapshot({"computedAt": "T", "population": None}) == ("T", None)


def test_vin_used_as_a_key_is_refused():
    ok, reason = _lv_mod.population_ok({"byVin": {"MRDN0000001000031": {"n": 1}}})
    assert not ok and "VIN-shaped" in reason


def test_password_client_pages_and_skips_clients_with_a_secret():
    idp = MagicMock()
    idp.list_user_pool_clients.side_effect = [
        {"UserPoolClients": [{"ClientId": "with-secret"}], "NextToken": "n1"},
        {"UserPoolClients": [{"ClientId": "plain"}]},
    ]
    descs = {"with-secret": {"ExplicitAuthFlows": ["ALLOW_USER_PASSWORD_AUTH"], "ClientSecret": "x"},
             "plain": {"ExplicitAuthFlows": ["ALLOW_USER_PASSWORD_AUTH"]}}
    idp.describe_user_pool_client.side_effect = lambda **kw: {"UserPoolClient": descs[kw["ClientId"]]}
    assert _lv_mod._password_client(idp, "pool") == "plain"
    assert idp.list_user_pool_clients.call_args_list[1].kwargs["NextToken"] == "n1"
