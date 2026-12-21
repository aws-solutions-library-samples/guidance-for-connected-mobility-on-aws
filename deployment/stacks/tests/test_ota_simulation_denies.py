# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The simulation worker task role cannot write the OTA tables (SDV OTA v1a, D29, security cycle 1 W1).

Its ``table/cms-<stage>-*`` write grant matches the campaigns, software bundles and software catalog
tables; an unconditional Deny per table takes each back out. Synthesizes SimulationStack alone.

Run:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_ota_simulation_denies.py -v
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
for _dir in (str(_DEPLOYMENT), str(_HERE)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from stacks import ota_stack as ota  # noqa: E402
from test_ota_policy_helpers import DDB_WRITE_ACTIONS, expand_actions, role_statements, roles_allowed  # noqa: E402

_STAGE = "staging"
_ACCOUNT = "123456789012"  # AWS documentation placeholder
_REGION = "us-west-2"
_WORKER = f"cms-{_STAGE}-simulation-worker-task-role-{_REGION}"
_TABLES = {name: f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{name}" for name in (
    ota.campaigns_table_name(_STAGE), ota.sw_bundles_table_name(_STAGE), ota.sw_catalog_table_name(_STAGE))}


@pytest.fixture(scope="module")
def worker_statements(tmp_path_factory) -> list[dict]:
    from aws_cdk import App, Environment
    from stacks.simulation_stack import SimulationStack
    import stacks._stage_config as stage_config

    overrides = {"DEPLOYMENT_STAGE": _STAGE, "SIM_IMAGE_MODE_CMS_SIM_SERVICE": "asset",
                 "SIM_IMAGE_ALLOW_STALE": "1", "DEPLOY_SIMULATION": "true"}
    saved = {k: os.environ.get(k) for k in overrides}
    os.environ.update(overrides)
    saved_dir = stage_config.CONFIG_DIR
    stage_config.CONFIG_DIR = tmp_path_factory.mktemp("no-stage-config")
    try:
        app = App()
        name = f"cms-{_STAGE}-simulation"
        SimulationStack(app, name, env=Environment(account=_ACCOUNT, region=_REGION))
        tpl = json.loads(json.dumps(app.synth().get_stack_by_name(name).template))
    finally:
        stage_config.CONFIG_DIR = saved_dir
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    roles = role_statements({name: tpl})
    assert _WORKER in roles, f"simulation worker task role missing (roles: {sorted(roles)})"
    return roles[_WORKER]


def test_worker_still_holds_the_stage_wide_write_grant(worker_statements):
    # The Deny below is what closes the tables; without the wildcard grant this file would pass vacuously.
    other = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-simulation-settings"
    assert roles_allowed({_WORKER: worker_statements}, DDB_WRITE_ACTIONS, other), "worker lost its table write grant"


@pytest.mark.parametrize("table", sorted(_TABLES))
def test_worker_cannot_write_ota_table(worker_statements, table):
    found = roles_allowed({_WORKER: worker_statements}, DDB_WRITE_ACTIONS, _TABLES[table])
    assert found == {}, f"simulation worker can write {table}: {found}"


@pytest.mark.parametrize("table", sorted(_TABLES))
def test_worker_denies_every_write_on_ota_table_without_condition(worker_statements, table):
    denied = set()
    for st in worker_statements:
        res = st.get("Resource", [])
        res = res if isinstance(res, list) else [res]
        if st.get("Effect") == "Deny" and not st.get("Condition") and _TABLES[table] in res:
            acts = st.get("Action", [])
            denied |= expand_actions(acts if isinstance(acts, list) else [acts], DDB_WRITE_ACTIONS)
    assert denied == set(DDB_WRITE_ACTIONS), f"{table}: worker Deny misses {sorted(set(DDB_WRITE_ACTIONS) - denied)}"
