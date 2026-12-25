# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Pins the demo-car → Meridian model table (spec 2026-12-07-retire-cms-fleet-model T2.2)."""
from __future__ import annotations

import os
import sys

import pytest
import yaml

_HERE = os.path.dirname(os.path.abspath(__file__))
_LIB = os.path.abspath(os.path.join(_HERE, "..", "_lib"))
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

import meridian_models as mm  # noqa: E402

_YAML = os.path.abspath(os.path.join(_HERE, "..", "..", "config", "fwe_model_manifests.yaml"))


@pytest.mark.parametrize("fuel,body,model", [
    ("gasoline", "Sedan", "MERIDIAN-MISTRAL"),
    ("gasoline", "Pickup", "MERIDIAN-MISTRAL"),
    ("diesel", "Van", "MERIDIAN-SIROCCO"),
    ("hybrid", "suv", "MERIDIAN-AZIMUTH"),
    ("electric", "sedan", "MERIDIAN-CRESTWIND"),
    ("electric", "Van", "MERIDIAN-ZEPHYR"),
    ("electric", "SUV", "MERIDIAN-WINDROSE"),
    ("electric", "Pickup", "MERIDIAN-WINDROSE"),
    ("electric", "", "MERIDIAN-WINDROSE"),
])
def test_the_table(fuel, body, model):
    assert mm.model_for(fuel, body) == model


@pytest.mark.parametrize("fuel", ["", "bev", "Electric", "ev", None, "CNG"])
def test_an_unknown_fuel_type_is_refused(fuel):
    with pytest.raises(ValueError):
        mm.model_for(fuel, "Sedan")


def test_every_model_named_is_in_the_yaml_with_the_matching_powertrain():
    models = yaml.safe_load(open(_YAML))["models"]
    for profile, name in mm.BY_POWERTRAIN.items():
        if profile == "HYBRID":
            # No hybrid line since the Azimuth went EV (critical events stage 2 T5.1). A seeded hybrid car still
            # names its pre-Q2 line; follow-on in the stage 2 RESUME (D5 gate then skips engine rules for it).
            assert name == "MERIDIAN-AZIMUTH" and models[name]["powertrain"] == "EV", name
            continue
        assert models[name]["powertrain"] == profile, name
    for name in set(mm.EV_BY_BODY.values()) | {mm.EV_DEFAULT}:
        assert models[name]["powertrain"] == "EV", name
