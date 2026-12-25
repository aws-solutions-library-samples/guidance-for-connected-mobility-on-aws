# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Shape of contract/platform-contract.json (spec 2026-12-17-platform-core-modules, interfaces.md)."""
import json
import re
from pathlib import Path

import jsonschema
import pytest

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = json.loads((ROOT / "contract" / "platform-contract.json").read_text())
SCHEMA = json.loads((ROOT / "contract" / "platform-contract.schema.json").read_text())
KEY_NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*(/[a-z0-9]+(-[a-z0-9]+)*)*$")


def all_key_names():
    return ([k["name"] for k in CONTRACT["keys"]] + [k["name"] for k in CONTRACT["synthTimeCoreKeys"]]
            + [k["name"] for k in CONTRACT["extensionKeys"]])


def test_schema_is_valid_draft_2020_12():
    jsonschema.Draft202012Validator.check_schema(SCHEMA)


def test_contract_matches_schema():
    errors = sorted(jsonschema.Draft202012Validator(SCHEMA).iter_errors(CONTRACT), key=lambda e: list(e.path))
    assert not errors, "\n".join(f"{list(e.path)}: {e.message}" for e in errors)


def test_schema_refuses_a_bad_key():
    bad = json.loads(json.dumps(CONTRACT))
    bad["keys"][0]["type"] = "SecureString"
    assert list(jsonschema.Draft202012Validator(SCHEMA).iter_errors(bad))


def test_key_names_are_lowercase_kebab_segments():
    bad = [n for n in all_key_names() if not KEY_NAME.match(n)]
    assert not bad, bad


def test_no_duplicate_key_names():
    names = all_key_names()
    assert sorted({n for n in names if names.count(n) > 1}) == []


def test_no_module_keys_among_core_keys():
    prefixes = tuple(m["prefix"] for m in CONTRACT["modules"].values())
    assert [k["name"] for k in CONTRACT["keys"] if k["name"].startswith(prefixes)] == []


def test_extension_requires_are_extension_or_module_prefix_keys():
    extension = {k["name"] for k in CONTRACT["extensionKeys"]}
    prefixes = {mid: m["prefix"] for mid, m in CONTRACT["modules"].items()}
    problems = []
    for key in CONTRACT["extensionKeys"]:
        if not key["name"].startswith(prefixes[key["module"]]):
            problems.append(f"{key['name']}: not under module {key['module']}'s prefix")
        for req in key.get("requires", []) + ([key["readyValueEquals"]] if "readyValueEquals" in key else []):
            if req not in extension and not req.startswith(tuple(prefixes.values())):
                problems.append(f"{key['name']}: requires {req}, not an extension or module key")
    assert not problems, problems


def test_group_names_unique():
    names = [g["name"] for g in CONTRACT["groups"]]
    assert sorted({n for n in names if names.count(n) > 1}) == []


def test_every_cdk_group_has_a_groups_key():
    cdk = {g["name"] for g in CONTRACT["groups"] if g["kind"] == "cdk"}
    keyed = {k["name"].split("/", 1)[1] for k in CONTRACT["keys"] if k["name"].startswith("groups/")}
    assert cdk == keyed


def test_platform_api_keys_are_m3():
    rows = [k for k in CONTRACT["keys"] if k["name"].startswith("api/")]
    assert rows and all(k["milestone"] == "M3" and k["writer"] == "platform-api" and "interimWriter" not in k
                        for k in rows)


def test_ws_url_is_written_by_ui_until_the_platform_api_exists():
    """ws-fanout reads ws/url from M1 (G3 T2: no import of cms-<stage>-ui-ws-endpoint); ui writes it until M3."""
    rows = [k for k in CONTRACT["keys"] if k["name"].startswith("ws/")]
    assert [k["name"] for k in rows] == ["ws/url"]
    assert rows[0]["writer"] == "platform-api" and rows[0].get("interimWriter") == "ui" and rows[0]["milestone"] == "M1"


def test_auth_keys_have_ui_as_interim_writer():
    rows = [k for k in CONTRACT["keys"]
            if k["name"].startswith(("auth/", "groups/")) or k["name"] == "contract-version"]
    assert rows and all(k["writer"] == "platform-auth" and k.get("interimWriter") == "ui"
                        and k["milestone"] == "M1" for k in rows)


def test_attribute_names_unique_and_families_do_not_collide():
    va = CONTRACT["vehicleAttributes"]
    names = [a["name"] for a in va["attributes"]] + [f["name"] for f in va["families"]]
    assert len(names) == len(set(names))


def test_owner_type_read_map_values_are_catalogue_values():
    va = CONTRACT["vehicleAttributes"]
    owner = next(a for a in va["attributes"] if a["name"] == "ownerType")
    read_map = va["ownerTypeReadMap"]
    assert set(read_map["exact"].values()) | {read_map["otherNonBlank"]} == set(owner["values"])
    assert read_map["exact"][read_map["ambiguousOf"]] == "customer"
