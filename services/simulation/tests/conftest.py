# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Merge the two ``_lib`` packages before any test module here is collected (see _lib_package.py)."""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.normpath(os.path.join(_HERE, "..", "..", ".."))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from _lib_package import use_lib_package  # noqa: E402

use_lib_package(os.path.join(_REPO, "deployment", "scripts"))
use_lib_package(os.path.join(_REPO, "services", "connectors", "oem1"))
