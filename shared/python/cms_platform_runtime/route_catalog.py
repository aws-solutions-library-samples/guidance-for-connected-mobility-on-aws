# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Route-owner catalog rows and the matcher (spec 2026-12-17-platform-core-modules, D6).

A catalog is a sequence of ``RouteOwner`` rows. A template such as ``/api/v1/vehicles/{id}/locations`` matches a
request path segment by segment: a literal segment matches only itself, and a ``{name}`` segment matches exactly one
non-empty segment. When several rows match, the row with the most literal segments wins, then the longest template.
Two best rows with the same score are ambiguous: ``owner_of`` then returns ``None`` (the caller answers 404), and
``check_unambiguous`` raises ``AmbiguousRoute`` so a catalog test fails before that can happen at run time.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Sequence

_PLACEHOLDER = re.compile(r"^\{[A-Za-z_][A-Za-z0-9_]*\}$")


class AmbiguousRoute(Exception):
    """Two catalog rows match the same request with the same score."""


@dataclass(frozen=True)
class RouteOwner:
    template: str
    owner: str
    methods: frozenset[str]
    data_classes: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if not isinstance(self.template, str) or not self.template.startswith("/"):
            raise ValueError(f"template must start with '/': {self.template!r}")
        if not self.owner:
            raise ValueError(f"{self.template}: owner is empty")
        methods = frozenset(m.upper() for m in self.methods)
        if not methods:
            raise ValueError(f"{self.template}: methods is empty (no all-methods row)")
        object.__setattr__(self, "methods", methods)
        object.__setattr__(self, "data_classes", frozenset(self.data_classes))

    def as_dict(self) -> dict:
        """JSON form; the Python field ``data_classes`` is ``dataClasses`` in JSON and docs."""
        return {"template": self.template, "owner": self.owner, "methods": sorted(self.methods),
                "dataClasses": sorted(self.data_classes)}


def _segments(path: str) -> list[str]:
    return path.split("/")[1:]


def _score(row: RouteOwner, segments: Sequence[str]) -> tuple[int, int] | None:
    """``(literal segment count, template length)`` when ``row`` matches the path segments, else ``None``."""
    parts = _segments(row.template)
    if len(parts) != len(segments):
        return None
    literals = 0
    for part, seg in zip(parts, segments):
        if _PLACEHOLDER.match(part):
            if not seg or "/" in seg:
                return None
        elif part == seg:
            literals += 1
        else:
            return None
    return literals, len(row.template)


def _ranked(method: str, path: str, routes: Iterable[RouteOwner]) -> list[tuple[tuple[int, int], RouteOwner]]:
    if not isinstance(path, str) or not path.startswith("/"):
        return []
    method = (method or "").upper()
    segments = _segments(path)
    scored = []
    for row in routes:
        if method not in row.methods:
            continue
        score = _score(row, segments)
        if score is not None:
            scored.append((score, row))
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored


def owner_of(method: str, path: str, routes) -> RouteOwner | None:
    """The row that owns ``method path``, or ``None`` when no row matches or the best two rows tie."""
    ranked = _ranked(method, path, routes)
    if not ranked:
        return None
    if len(ranked) > 1 and ranked[0][0] == ranked[1][0]:
        return None
    return ranked[0][1]


def _shape(template: str) -> tuple[str, ...]:
    return tuple("{}" if _PLACEHOLDER.match(p) else p for p in _segments(template))


def check_unambiguous(routes, corpus) -> None:
    """Raise ``AmbiguousRoute`` when two rows can match one request with the same score.

    Checks every pair of rows with the same template shape (placeholder names ignored) and overlapping methods, then
    every corpus request (``{"method", "path", ...}`` mappings or ``(method, path)`` pairs).
    """
    rows = list(routes)
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            if _shape(a.template) == _shape(b.template) and a.methods & b.methods:
                raise AmbiguousRoute(f"{a.template} and {b.template} both serve {sorted(a.methods & b.methods)}")
    for entry in corpus:
        if isinstance(entry, Mapping):
            method, path = entry["method"], entry["path"]
        else:
            method, path = entry
        ranked = _ranked(method, path, rows)
        if len(ranked) > 1 and ranked[0][0] == ranked[1][0]:
            raise AmbiguousRoute(f"{method} {path}: {ranked[0][1].template} and {ranked[1][1].template} "
                                 f"match with the same score {ranked[0][0]}")
