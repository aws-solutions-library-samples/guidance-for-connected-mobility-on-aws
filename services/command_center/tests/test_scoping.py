"""§ D4 scoping: each row of the D4 table, the empty-fleet cases, unknown groups."""
from __future__ import annotations

import pytest

import scoping
from conftest import CS_TOKEN


def claims(groups, fleets=None, token=None):
    c = {"cognito:groups": groups, **(CS_TOKEN if token is None else token)}
    if fleets is not None:
        c["custom:fleetIds"] = fleets
    return c


@pytest.mark.parametrize("group", ["connected-services", "product-engineer", "platform-admin"])
def test_maker_groups_read_population(group):
    assert scoping.caller_scopes(claims(group, "f1")) == (["all"], True)


def test_platform_admin_with_connected_services_reads_population():
    assert scoping.caller_scopes(claims("[connected-services, platform-admin]")) == (["all"], True)


def test_fleet_viewer_reads_all_without_population():
    assert scoping.caller_scopes(claims("fleet-viewer")) == (["all"], False)


@pytest.mark.parametrize("group", ["fleet-operator", "fleet-guest", "dispatcher"])
def test_scoped_groups_read_their_fleets(group):
    scopes, population = scoping.caller_scopes(claims(group, "f2,f1,f2"))
    assert scopes == ["f1", "f2"]
    assert population is False


def test_scoped_list_claim_shape():
    assert scoping.caller_scopes(claims(["fleet-operator"], ["f1", " f3 "])) == (["f1", "f3"], False)


@pytest.mark.parametrize("fleets", [[], [""], ["all"], "", "all", " , all ,"])
def test_empty_fleet_list_is_empty_never_all(fleets):
    scopes, population = scoping.caller_scopes(claims("fleet-operator", fleets))
    assert scopes == []
    assert scopes is not None
    assert population is False


def test_scoped_caller_without_claim_is_empty():
    assert scoping.caller_scopes(claims("dispatcher")) == ([], False)


@pytest.mark.parametrize("groups", ["", "fleet-admin", "[]", "random,other"])
def test_unknown_groups_refused(groups):
    assert scoping.caller_scopes(claims(groups, "f1")) == (None, False)


def test_no_claims_refused():
    assert scoping.caller_scopes({}) == (None, False)


@pytest.mark.parametrize("value,ok", [("f1", True), ("all", False), ("", False), ("  ", False),
                                      (None, False), (3, False)])
def test_fleet_scope_ok(value, ok):
    assert scoping.fleet_scope_ok(value) is ok
