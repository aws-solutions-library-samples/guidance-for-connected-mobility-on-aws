"""Command Center tile providers (spec 2026-12-11-command-center § D3, figures.md).

Each module exposes ``read(env, clients, now) -> {scope: figures}`` with ``"all"`` always
present. A read error becomes ``figures_failed`` for every scope; providers never raise.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Clients:
    """``ddb``: a boto3 DynamoDB resource (``.Table(name)``). ``s3``: a boto3 S3 client."""

    ddb: Any
    s3: Any
