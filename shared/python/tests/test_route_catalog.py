# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Route-owner matcher (spec 2026-12-17-platform-core-modules, D6)."""
import pytest

from cms_platform_runtime.route_catalog import AmbiguousRoute, RouteOwner, check_unambiguous, owner_of

F = frozenset

ROUTES = (
    RouteOwner("/api/v1/vehicles", "platform", F({"GET", "POST"})),
    RouteOwner("/api/v1/vehicles/{id}", "platform", F({"GET", "PUT"})),
    RouteOwner("/api/v1/vehicles/{id}/locations", "fleet", F({"GET"})),
    RouteOwner("/api/v1/vehicles/{id}/attributes", "platform", F({"GET", "PATCH"})),
    RouteOwner("/api/v1/vehicles/summary", "fleet", F({"GET"})),
    RouteOwner("/api/v1/fleets/{fleetId}/vehicles/{id}", "fleet", F({"GET"})),
)


def test_literal_row():
    assert owner_of("GET", "/api/v1/vehicles", ROUTES).template == "/api/v1/vehicles"


def test_placeholder_matches_one_segment():
    assert owner_of("GET", "/api/v1/vehicles/MRSYN00000000001/locations", ROUTES).owner == "fleet"


def test_placeholder_does_not_match_two_segments():
    assert owner_of("GET", "/api/v1/vehicles/a/b/locations", ROUTES) is None
    assert owner_of("GET", "/api/v1/vehicles/a/b", ROUTES) is None


def test_placeholder_does_not_match_empty_segment():
    assert owner_of("GET", "/api/v1/vehicles//locations", ROUTES) is None


def test_more_literal_segments_win():
    # "/api/v1/vehicles/summary" matches both the literal row and "{id}"; the literal row wins.
    assert owner_of("GET", "/api/v1/vehicles/summary", ROUTES).template == "/api/v1/vehicles/summary"
    assert owner_of("GET", "/api/v1/vehicles/MRSYN00000000001", ROUTES).template == "/api/v1/vehicles/{id}"


def test_longest_template_breaks_a_literal_tie():
    rows = (
        RouteOwner("/a/{x}", "fleet", F({"GET"})),
        RouteOwner("/a/{longer}", "platform", F({"POST", "GET"})),
    )
    # Same shape, so check_unambiguous refuses the pair, but owner_of still ranks by length.
    assert owner_of("GET", "/a/1", rows).owner == "platform"


def test_method_must_match():
    assert owner_of("DELETE", "/api/v1/vehicles", ROUTES) is None
    assert owner_of("patch", "/api/v1/vehicles/v1/attributes", ROUTES).owner == "platform"


def test_unmatched_path_is_none():
    assert owner_of("GET", "/api/v1/unknown", ROUTES) is None
    assert owner_of("GET", "api/v1/vehicles", ROUTES) is None
    assert owner_of("GET", "/api/v1/vehicles/", ROUTES) is None


def test_trailing_tie_returns_none():
    rows = (
        RouteOwner("/a/{x}/c", "fleet", F({"GET"})),
        RouteOwner("/a/b/{y}", "platform", F({"GET"})),
    )
    assert owner_of("GET", "/a/b/c", rows) is None


def test_check_unambiguous_passes_a_clean_catalog():
    corpus = [
        {"method": "GET", "path": "/api/v1/vehicles", "row": "/api/v1/vehicles"},
        {"method": "GET", "path": "/api/v1/vehicles/summary", "row": "/api/v1/vehicles/summary"},
        ("GET", "/api/v1/fleets/fleet-syn-1/vehicles/MRSYN00000000001"),
    ]
    check_unambiguous(ROUTES, corpus)


def test_check_unambiguous_raises_on_a_corpus_tie():
    rows = ROUTES + (
        RouteOwner("/a/{x}/c", "fleet", F({"GET"})),
        RouteOwner("/a/b/{y}", "platform", F({"GET"})),
    )
    with pytest.raises(AmbiguousRoute):
        check_unambiguous(rows, [{"method": "GET", "path": "/a/b/c"}])


def test_check_unambiguous_raises_on_two_rows_of_one_shape():
    rows = (
        RouteOwner("/api/v1/vehicles/{id}", "platform", F({"GET"})),
        RouteOwner("/api/v1/vehicles/{vin}", "fleet", F({"GET", "DELETE"})),
    )
    with pytest.raises(AmbiguousRoute):
        check_unambiguous(rows, [])


def test_same_shape_disjoint_methods_is_fine():
    rows = (
        RouteOwner("/api/v1/vehicles/{id}", "platform", F({"GET"})),
        RouteOwner("/api/v1/vehicles/{vin}", "fleet", F({"DELETE"})),
    )
    check_unambiguous(rows, [("GET", "/api/v1/vehicles/x"), ("DELETE", "/api/v1/vehicles/x")])


def test_empty_methods_refused():
    with pytest.raises(ValueError):
        RouteOwner("/api/v1/vehicles", "platform", F())


def test_methods_normalized_and_serialized():
    row = RouteOwner("/x", "sdv", F({"get"}), F({"location"}))
    assert row.methods == F({"GET"})
    assert row.as_dict() == {"template": "/x", "owner": "sdv", "methods": ["GET"], "dataClasses": ["location"]}
    assert RouteOwner("/x", "sdv", F({"GET"})).data_classes == F()
