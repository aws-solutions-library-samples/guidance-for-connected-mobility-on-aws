# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Old VSS paths accepted as aliases of their VSS 6.1 paths, for inputs that name signals by path only.

Spec ``.kiro/specs/2026-12-07-vss-6-1-signal-alignment`` D8: after the rename, inputs with no
signal ID (A1 scenario files, the data-processing decoder-manifest ``POST`` body) accept an old
path as an alias of its new one, mapped by the renames file, with a WARN naming the old path.
These are input aliases for the alias period, never stored names: callers store the new path.

The renames file's one copy in source is ``deployment/config/vss/renames-6.1.json``. Each unit
that ships this module copies it at build time into its staged ``_shared/vss/`` (spec D5;
``simulation_stack._bundle_sim_lambda``, ``simulation_stack._stage_sim_service_context``,
``data_processing_stack._bundle_data_processing_lambda``). Run from source, the canonical file is
read instead. Neither present is an error (fail closed): an alias table that silently loads
empty would refuse every old-path input with a misleading message, or worse, let a caller think
there are no renames.

stdlib only (the Lambda bundles carry no third-party packages).
"""
from __future__ import annotations

import json
import logging
import pathlib
from typing import Collection, Optional, Tuple

RENAMES_FILE_NAME = "renames-6.1.json"

# In a staged bundle: <unit>/_shared/vss/renames-6.1.json (next to this module).
_BUNDLED_PATH = pathlib.Path(__file__).resolve().parent / "vss" / RENAMES_FILE_NAME
# From source: services/_shared/ -> repo root -> deployment/config/vss/.
_SOURCE_PATH = (pathlib.Path(__file__).resolve().parent.parent.parent
                / "deployment" / "config" / "vss" / RENAMES_FILE_NAME)

_LOG = logging.getLogger(__name__)
_CACHE: Optional[dict] = None


class RenamesUnavailable(RuntimeError):
    """The renames file is missing or malformed. Callers must not treat this as 'no renames'."""


def _candidate_paths() -> Tuple[pathlib.Path, ...]:
    return (_BUNDLED_PATH, _SOURCE_PATH)


def _validate(data) -> dict:
    if not isinstance(data, dict) or not data:
        raise RenamesUnavailable("renames file must be a non-empty JSON object")
    for old, new in data.items():
        if not (isinstance(old, str) and isinstance(new, str)
                and old.startswith("Vehicle.") and new.startswith("Vehicle.")):
            raise RenamesUnavailable(f"renames entry is not Vehicle. path -> Vehicle. path: {old!r}")
        if old == new:
            raise RenamesUnavailable(f"renames entry maps a path to itself: {old!r}")
        if new in data:
            raise RenamesUnavailable(f"renames entry is chained (its new path is also an old path): {old!r}")
    return dict(data)


def load_renames() -> dict:
    """Return ``{old_path: new_path}``; the bundled copy wins over the source copy. Cached per process.

    Raises ``RenamesUnavailable`` when neither copy exists or the file is malformed.
    """
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    for path in _candidate_paths():
        if path.is_file():
            try:
                with path.open("r", encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, ValueError) as exc:
                raise RenamesUnavailable(f"cannot read {path}: {exc}") from exc
            _CACHE = _validate(data)
            return _CACHE
    raise RenamesUnavailable(
        f"{RENAMES_FILE_NAME} not found at {_BUNDLED_PATH} (bundle) or {_SOURCE_PATH} (source); "
        "the unit's bundler must copy deployment/config/vss/" + RENAMES_FILE_NAME
    )


def resolve_alias(path: str, known: Collection[str], *, context: str = "") -> Tuple[str, Optional[str]]:
    """Resolve an input path against ``known`` paths, accepting an old path as an alias.

    Returns ``(resolved, old)``:
    - ``path`` is in ``known``: ``(path, None)``. A path still current wins over a rename entry, so
      this is correct before and after a row's rename lands.
    - ``path`` is an old path whose new path is in ``known``: ``(new, path)``, with a WARN.
    - otherwise: ``(path, None)``; the caller refuses it as it would any unknown path.
    """
    if path in known:
        return path, None
    new = load_renames().get(path)
    if new is not None and new in known:
        _LOG.warning("VSS 6.1 alias%s: old path %s accepted as %s",
                     f" ({context})" if context else "", path, new)
        return new, path
    return path, None
