# SPDX-License-Identifier: Apache-2.0
"""Synth tests for LKS grants and env vars in DataProcessingStack (T3.3a).

What this file pins
-------------------
* STATE_TEMPLATES_TABLE env var is set to cms-{stage}-state-templates.
* LKS_VEHICLE_STATE_TABLE env var is set to cms-{stage}-lks-vehicle-state.
* LKS_SETTINGS_JSON env var is a valid JSON object (non-empty).
* LKS state-templates grant: exact actions (GetItem, PutItem, UpdateItem,
  DeleteItem, Scan on the table; Query on the vin-index GSI).
  No action may target a wildcard resource (e.g. table/*).
* LKS vehicle-state grant: GetItem + Query on the table, read-only.

Mutations verified before commit (each edit-and-revert, recorded in hand-back):
  MH2: LKS state-templates resource widened to '*' or 'table/*'
       → test_lks_state_templates_no_wildcard_resource FAIL
  MH3: vehicle-state grant includes UpdateItem (write)
       → test_lks_vehicle_state_read_only FAIL

Run (from deployment/):
    .venv/bin/python -m pytest -q stacks/tests/test_data_processing_stack_lks.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# sys.path setup
# ---------------------------------------------------------------------------

_HERE = Path(__file__).resolve().parent     # deployment/stacks/tests/
_STACKS = _HERE.parent                      # deployment/stacks/
_DEPLOYMENT = _STACKS.parent               # deployment/

for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_STACK_NAME = f"cms-{_STAGE}-data-processing"

_STATE_TEMPLATES_TABLE = f"cms-{_STAGE}-state-templates"
_VEHICLE_STATE_TABLE = f"cms-{_STAGE}-lks-vehicle-state"
_STATE_TEMPLATES_ARN = (
    f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_STATE_TEMPLATES_TABLE}"
)
_STATE_TEMPLATES_VIN_INDEX_ARN = f"{_STATE_TEMPLATES_ARN}/index/vin-index"
_VEHICLE_STATE_ARN = (
    f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_VEHICLE_STATE_TABLE}"
)


# ---------------------------------------------------------------------------
# Synth helper
# ---------------------------------------------------------------------------

def _synth_stack() -> dict:
    """Synthesise DataProcessingStack and return the CFN template dict.

    Skips the test if aws_cdk is not installed (ImportError).
    Any other failure (bad config, missing file, CDK validation error) is
    propagated as a test ERROR so a broken stack cannot silently pass as
    '12 skipped, exit 0'.  See W3 (S-E mutant) in review-g3b-cycle1.md.
    """
    try:
        from aws_cdk import App, Environment
        from stacks.data_processing_stack import DataProcessingStack
    except ImportError as exc:
        pytest.skip(f"aws_cdk or DataProcessingStack unavailable: {exc}")

    env = {"DEPLOYMENT_STAGE": _STAGE}
    app = App(context={
        f"cms-{_STAGE}-ui-user-pool-arn": (
            f"arn:aws:cognito-idp:{_REGION}:{_ACCOUNT}:userpool/dummy"
        ),
    })
    with __import__("unittest.mock", fromlist=["patch"]).patch.dict(os.environ, env):
        DataProcessingStack(
            app,
            _STACK_NAME,
            env=Environment(account=_ACCOUNT, region=_REGION),
        )
    raw = app.synth().get_stack_by_name(_STACK_NAME).template
    return json.loads(json.dumps(raw))


@pytest.fixture(scope="module")
def template() -> dict:
    return _synth_stack()


# ---------------------------------------------------------------------------
# Shared helpers (mirror test_lks_stack.py)
# ---------------------------------------------------------------------------

def _of_type(t: dict, cfn_type: str) -> dict[str, dict]:
    return {k: v for k, v in t.get("Resources", {}).items() if v["Type"] == cfn_type}


def _resolve(node, template: dict | None = None):
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        if set(node) == {"Ref"}:
            ref = node["Ref"]
            if ref == "AWS::Partition":
                return "aws"
            if ref == "AWS::AccountId":
                return _ACCOUNT
            if ref == "AWS::Region":
                return _REGION
            return f"{{Ref:{ref}}}"
        if "Fn::Join" in node:
            sep, parts = node["Fn::Join"]
            return sep.join(_resolve(p, template) for p in parts)
        if "Fn::GetAtt" in node and template is not None:
            logical_id, attr = node["Fn::GetAtt"]
            res = template.get("Resources", {}).get(logical_id, {})
            if attr == "Arn":
                res_type = res.get("Type", "")
                if res_type == "AWS::DynamoDB::Table":
                    table_name = _resolve(
                        res.get("Properties", {}).get("TableName", logical_id), template
                    )
                    return f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{table_name}"
            return f"{{GetAtt:{logical_id}.{attr}}}"
        return str(node)
    if isinstance(node, list):
        return [_resolve(p, template) for p in node]
    return node


def _all_iam_statements(t: dict) -> list[dict]:
    stmts: list[dict] = []
    for res in _of_type(t, "AWS::IAM::Policy").values():
        doc = res.get("Properties", {}).get("PolicyDocument", {})
        stmts.extend(doc.get("Statement", []))
    for res in _of_type(t, "AWS::IAM::Role").values():
        for pol in res.get("Properties", {}).get("Policies", []):
            doc = pol.get("PolicyDocument", {})
            stmts.extend(doc.get("Statement", []))
    for res in _of_type(t, "AWS::IAM::RolePolicy").values():
        doc = res.get("Properties", {}).get("PolicyDocument", {})
        stmts.extend(doc.get("Statement", []))
    return stmts


def _resources_as_strings(stmt: dict, template: dict | None = None) -> list[str]:
    raw = stmt.get("Resource", [])
    if isinstance(raw, str):
        return [_resolve(raw, template)]
    if isinstance(raw, list):
        return [_resolve(r, template) for r in raw]
    return [_resolve(raw, template)]


def _actions_as_strings(stmt: dict) -> list[str]:
    raw = stmt.get("Action", [])
    if isinstance(raw, str):
        return [raw]
    return list(raw)


def _lambda_env(t: dict) -> dict:
    """Return the environment variables of the first Lambda function."""
    lambdas = _of_type(t, "AWS::Lambda::Function")
    # Pick the data-processing-api Lambda (not deployment helpers)
    for _, props in lambdas.items():
        fn_name = _resolve(
            props.get("Properties", {}).get("FunctionName", ""), t
        )
        if "data-processing-api" in fn_name:
            env_vars = (
                props.get("Properties", {})
                .get("Environment", {})
                .get("Variables", {})
            )
            return {k: _resolve(v, t) for k, v in env_vars.items()}
    # Fallback: return first Lambda's env
    for _, props in lambdas.items():
        env_vars = (
            props.get("Properties", {})
            .get("Environment", {})
            .get("Variables", {})
        )
        return {k: _resolve(v, t) for k, v in env_vars.items()}
    return {}


# ---------------------------------------------------------------------------
# Env var tests
# ---------------------------------------------------------------------------

class TestLksEnvVars:
    """Verify that LKS env vars are present in the Lambda."""

    def test_state_templates_table_env_var(self, template):
        env = _lambda_env(template)
        assert "STATE_TEMPLATES_TABLE" in env, (
            "STATE_TEMPLATES_TABLE env var must be set on the data-processing Lambda"
        )
        assert env["STATE_TEMPLATES_TABLE"] == _STATE_TEMPLATES_TABLE

    def test_lks_vehicle_state_table_env_var(self, template):
        env = _lambda_env(template)
        assert "LKS_VEHICLE_STATE_TABLE" in env, (
            "LKS_VEHICLE_STATE_TABLE env var must be set on the data-processing Lambda"
        )
        assert env["LKS_VEHICLE_STATE_TABLE"] == _VEHICLE_STATE_TABLE

    def test_lks_settings_json_env_var_is_valid_json(self, template):
        env = _lambda_env(template)
        assert "LKS_SETTINGS_JSON" in env, (
            "LKS_SETTINGS_JSON env var must be set on the data-processing Lambda"
        )
        raw = env["LKS_SETTINGS_JSON"]
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            pytest.fail(f"LKS_SETTINGS_JSON is not valid JSON: {exc}")
        assert "maxSignalsPerTemplate" in parsed, (
            "LKS_SETTINGS_JSON must contain maxSignalsPerTemplate"
        )

    def test_lks_settings_json_has_no_manifest_name(self, template):
        """Retire spec D4: LKS checks every ACTIVE model, so the
        single-manifest setting is gone from the settings the Lambda receives."""
        env = _lambda_env(template)
        parsed = json.loads(env["LKS_SETTINGS_JSON"])
        assert "maxSignalsPerTemplate" in parsed
        assert "manifestName" not in parsed, (
            "LKS_SETTINGS_JSON must not contain manifestName"
        )


# ---------------------------------------------------------------------------
# Grant tests
# ---------------------------------------------------------------------------

class TestLksGrants:
    """Verify that the IAM grants for LKS tables are correct and scoped."""

    def _stmts_with_resource(self, template: dict, expected_resource: str) -> list[dict]:
        """Return IAM statements whose resolved resources include expected_resource."""
        stmts = _all_iam_statements(template)
        result = []
        for stmt in stmts:
            resources = _resources_as_strings(stmt, template)
            if any(expected_resource in r for r in resources):
                result.append(stmt)
        return result

    def _stmt_by_sid(self, template: dict, sid: str) -> dict | None:
        """Return the IAM statement with the given Sid, or None."""
        for stmt in _all_iam_statements(template):
            if stmt.get("Sid") == sid:
                return stmt
        return None

    # ── state-templates table ────────────────────────────────────────────

    def test_lks_state_templates_no_wildcard_resource(self, template):
        """MH2 guard: LksStateTemplatesReadWrite must target exactly the named table.

        Uses the Sid to identify our statement precisely — no CDK-generated
        grant uses a Sid, so this is unambiguous.  The resource must be the exact
        table ARN, not a wildcard such as 'table/*' or 'table/cms-staging-*'.
        """
        stmt = self._stmt_by_sid(template, "LksStateTemplatesReadWrite")
        assert stmt is not None, (
            "LksStateTemplatesReadWrite statement not found in the template"
        )
        resources = _resources_as_strings(stmt, template)
        assert len(resources) == 1, (
            f"LksStateTemplatesReadWrite must target exactly one resource; "
            f"got {resources}"
        )
        r = resources[0]
        # Must NOT be a wildcard
        assert r != "*", f"MH2: resource must not be '*'; got {r}"
        assert not r.endswith("/*"), f"MH2: resource must not end with '/*'; got {r}"
        assert not r.endswith("-*"), f"MH2: resource must not end with '-*'; got {r}"
        # Must be exactly the expected ARN
        assert r == _STATE_TEMPLATES_ARN, (
            f"MH2: expected resource {_STATE_TEMPLATES_ARN!r}, got {r!r}"
        )

    def test_lks_state_templates_write_actions_present(self, template):
        """The Lambda must have PutItem (create), UpdateItem (update),
        DeleteItem (delete) on the state-templates table.
        """
        stmt = self._stmt_by_sid(template, "LksStateTemplatesReadWrite")
        assert stmt is not None, "LksStateTemplatesReadWrite statement not found"
        actions = _actions_as_strings(stmt)
        required = {"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"}
        missing = required - set(actions)
        assert not missing, (
            f"state-templates table is missing required write actions: {missing}"
        )

    def test_lks_state_templates_scan_present(self, template):
        """The Lambda must have Scan on the state-templates table (for list_templates)."""
        stmt = self._stmt_by_sid(template, "LksStateTemplatesReadWrite")
        assert stmt is not None, "LksStateTemplatesReadWrite statement not found"
        actions = _actions_as_strings(stmt)
        assert "dynamodb:Scan" in actions, (
            "state-templates table must have dynamodb:Scan for list_templates"
        )

    def test_lks_state_templates_table_actions_exact(self, template):
        """The table statement carries exactly the calls the template modules make.

        Query is on the table itself: ``state_templates_store.list_assignments`` reads a
        template's ASSIGN# rows by pk (not through vin-index). Without it every GET by name,
        PUT and DELETE fails with AccessDenied. No BatchWrite, no Transact, no wildcard.
        """
        stmt = self._stmt_by_sid(template, "LksStateTemplatesReadWrite")
        assert stmt is not None, "LksStateTemplatesReadWrite statement not found"
        assert set(_actions_as_strings(stmt)) == {
            "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem",
            "dynamodb:DeleteItem", "dynamodb:Query", "dynamodb:Scan",
        }

    def test_lks_state_templates_vin_index_query_present(self, template):
        """The Lambda must have Query on the vin-index GSI."""
        stmt = self._stmt_by_sid(template, "LksStateTemplatesVinIndexQuery")
        assert stmt is not None, "LksStateTemplatesVinIndexQuery statement not found"
        actions = _actions_as_strings(stmt)
        resources = _resources_as_strings(stmt, template)
        assert "dynamodb:Query" in actions, (
            "state-templates vin-index must have dynamodb:Query for assignment lookups"
        )
        assert any("vin-index" in r for r in resources), (
            f"LksStateTemplatesVinIndexQuery must target the vin-index GSI; got {resources}"
        )

    def test_lks_state_templates_vin_index_actions_exact(self, template):
        """S-F guard: LksStateTemplatesVinIndexQuery carries exactly {dynamodb:Query}.

        No extra action (such as Scan) may be on the vin-index statement.

        Mutant S-F: + dynamodb:Scan on the vin-index statement → this test FAILS.
        """
        stmt = self._stmt_by_sid(template, "LksStateTemplatesVinIndexQuery")
        assert stmt is not None, "LksStateTemplatesVinIndexQuery statement not found"
        assert set(_actions_as_strings(stmt)) == {"dynamodb:Query"}, (
            "S-F: LksStateTemplatesVinIndexQuery must carry exactly {dynamodb:Query}; "
            f"got {set(_actions_as_strings(stmt))!r}"
        )

    def test_lks_vehicle_state_union_actions_exact(self, template):
        """S-G guard: union of actions across ALL statements targeting the vehicle-state ARN.

        A statement without a Sid (e.g. dynamodb:* on lks-vehicle-state added outside
        our grants) would not be found by _stmt_by_sid but would still widen the role.
        Taking the union catches it.

        Mutant S-G: new Sid-less statement grants dynamodb:* on lks-vehicle-state →
        the union includes extra actions → this test FAILS.
        """
        all_actions: set[str] = set()
        for stmt in _all_iam_statements(template):
            if stmt.get("Effect") == "Allow":
                resources = _resources_as_strings(stmt, template)
                if any(r == _VEHICLE_STATE_ARN for r in resources):
                    all_actions.update(_actions_as_strings(stmt))
        assert all_actions == {"dynamodb:GetItem"}, (
            f"S-G: union of actions on {_VEHICLE_STATE_ARN!r} across all statements "
            f"must equal {{dynamodb:GetItem}}; got {sorted(all_actions)!r}"
        )

    # ── vehicle-state table ───────────────────────────────────────────────

    def test_lks_vehicle_state_read_only(self, template):
        """MH3 guard: the vehicle-state grant must NOT include write actions.

        Uses the Sid 'LksVehicleStateRead' to identify the statement precisely.
        """
        stmt = self._stmt_by_sid(template, "LksVehicleStateRead")
        assert stmt is not None, "LksVehicleStateRead statement not found"
        actions = _actions_as_strings(stmt)
        write_actions = [a for a in actions if a in (
            "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem",
        )]
        assert not write_actions, (
            f"MH3: vehicle-state grant must be read-only; "
            f"found unexpected write actions: {write_actions}"
        )

    def test_lks_vehicle_state_get_item_present(self, template):
        """The Lambda must have GetItem on the vehicle-state table."""
        stmt = self._stmt_by_sid(template, "LksVehicleStateRead")
        assert stmt is not None, "LksVehicleStateRead statement not found"
        actions = _actions_as_strings(stmt)
        assert "dynamodb:GetItem" in actions, (
            "vehicle-state table must have dynamodb:GetItem"
        )

    def test_lks_vehicle_state_actions_exact(self, template):
        """S-A/S-C guard: LksVehicleStateRead carries exactly {GetItem}.

        Only GetItem is called (_cars_watching reads SESSION# items by exact key).
        Query was removed (S1 suggestion) to avoid granting access beyond what
        the code actually calls.  Any write or batch action would be broader than
        needed.

        Mutant S-C: LksVehicleStateRead gains BatchWriteItem → this test FAILS.
        """
        stmt = self._stmt_by_sid(template, "LksVehicleStateRead")
        assert stmt is not None, "LksVehicleStateRead statement not found"
        assert set(_actions_as_strings(stmt)) == {"dynamodb:GetItem"}, (
            "S-C: LksVehicleStateRead must carry exactly {GetItem}; "
            f"got {set(_actions_as_strings(stmt))!r}"
        )

    def test_lks_vehicle_state_no_wildcard_resource(self, template):
        """S-A guard: LksVehicleStateRead must target exactly the vehicle-state table ARN.

        A wildcard ('*' or any '/*' suffix) would grant GetItem on every DynamoDB table
        in the account.  Exact-ARN pin prevents the grant scope from drifting.

        Mutant S-A: resource widened to '*' → this test FAILS.
        """
        stmt = self._stmt_by_sid(template, "LksVehicleStateRead")
        assert stmt is not None, "LksVehicleStateRead statement not found"
        resources = _resources_as_strings(stmt, template)
        assert len(resources) == 1, (
            f"LksVehicleStateRead must target exactly one resource; got {resources}"
        )
        r = resources[0]
        assert r != "*", f"S-A: LksVehicleStateRead resource must not be '*'; got {r!r}"
        assert not r.endswith("/*"), (
            f"S-A: LksVehicleStateRead resource must not end with '/*'; got {r!r}"
        )
        assert r == _VEHICLE_STATE_ARN, (
            f"S-A: expected resource {_VEHICLE_STATE_ARN!r}, got {r!r}"
        )

    def test_lks_state_templates_vin_index_exact_resource(self, template):
        """S-B guard: LksStateTemplatesVinIndexQuery must target exactly the vin-index ARN.

        No additional resource (including '*') may be present.  The existing
        'any vin-index in resources' check passes even if '*' is added alongside
        the real ARN; this test catches that case because it checks len == 1.

        Mutant S-B: resource list gains '*' → len(resources) == 2 → FAILS.
        """
        stmt = self._stmt_by_sid(template, "LksStateTemplatesVinIndexQuery")
        assert stmt is not None, "LksStateTemplatesVinIndexQuery statement not found"
        resources = _resources_as_strings(stmt, template)
        assert len(resources) == 1, (
            f"S-B: LksStateTemplatesVinIndexQuery must target exactly one resource; "
            f"got {resources}"
        )
        r = resources[0]
        assert r != "*", (
            f"S-B: LksStateTemplatesVinIndexQuery resource must not be '*'; got {r!r}"
        )
        assert r == _STATE_TEMPLATES_VIN_INDEX_ARN, (
            f"S-B: expected {_STATE_TEMPLATES_VIN_INDEX_ARN!r}, got {r!r}"
        )


# ---------------------------------------------------------------------------
# Bundle content test (W2 / S-D)
# ---------------------------------------------------------------------------

class TestDataProcessingLambdaBundle:
    """Verify that _bundle_data_processing_lambda() stages _shared/ correctly.

    Mutant S-D: the ``shutil.copytree(_SHARED_SRC_DIR, ...)`` call is removed →
    the _shared/ directory is absent from the staged asset and every
    /state-templates call on AWS raises ModuleNotFoundError and returns 500.
    The test suite currently doesn't catch this because tests put services/ on
    sys.path, so the import always works in test.

    Fix: assert that the staged build dir contains _shared/ and the state-templates
    modules before the test suite finishes.
    """

    def test_bundle_contains_shared_package(self):
        """S-D guard: the staged asset must include _shared/__init__.py."""
        try:
            from stacks.data_processing_stack import _bundle_data_processing_lambda, _DATA_PROC_BUILD_DIR
        except ImportError as exc:
            pytest.skip(f"DataProcessingStack unavailable: {exc}")

        build_dir = Path(_bundle_data_processing_lambda())
        shared_init = build_dir / "_shared" / "__init__.py"
        assert shared_init.exists(), (
            f"S-D: _shared/__init__.py must be present in the staged Lambda asset "
            f"(bundle at {build_dir}); mutant: remove the copytree call → FAIL"
        )

    def test_bundle_contains_shared_lks_modules(self):
        """S-D guard: the staged asset must include _shared/lks_items.py and state_template_ids.py."""
        try:
            from stacks.data_processing_stack import _bundle_data_processing_lambda, _DATA_PROC_BUILD_DIR
        except ImportError as exc:
            pytest.skip(f"DataProcessingStack unavailable: {exc}")

        build_dir = Path(_bundle_data_processing_lambda())
        for module in ("lks_items.py", "state_template_ids.py"):
            path = build_dir / "_shared" / module
            assert path.exists(), (
                f"S-D: _shared/{module} must be present in the staged Lambda asset; "
                f"mutant: remove copytree → FAIL"
            )

    def test_bundle_contains_vss_aliases_and_renames_file(self):
        """VSS 6.1 D8 guard: the decoder-manifest POST's alias module and a byte-equal renames file ship.

        Mutant: the renames copy removed from the bundler → FAIL (the Lambda would 500 on every old path).
        """
        try:
            from stacks.data_processing_stack import _bundle_data_processing_lambda
        except ImportError as exc:
            pytest.skip(f"DataProcessingStack unavailable: {exc}")

        build_dir = Path(_bundle_data_processing_lambda())
        assert (build_dir / "_shared" / "vss_aliases.py").is_file()
        staged = build_dir / "_shared" / "vss" / "renames-6.1.json"
        canonical = Path(__file__).resolve().parents[2] / "config" / "vss" / "renames-6.1.json"
        assert staged.is_file(), f"{staged} missing from the staged data-processing asset"
        assert staged.read_bytes() == canonical.read_bytes()

    def test_bundle_contains_state_templates_modules(self):
        """S-D guard: the staged asset must include the state_templates_*.py modules."""
        try:
            from stacks.data_processing_stack import _bundle_data_processing_lambda
        except ImportError as exc:
            pytest.skip(f"DataProcessingStack unavailable: {exc}")

        build_dir = Path(_bundle_data_processing_lambda())
        for module in (
            "state_templates_api.py",
            "state_templates_assign.py",
            "state_templates_store.py",
        ):
            path = build_dir / module
            assert path.exists(), (
                f"S-D: {module} must be present in the staged Lambda asset; "
                f"got {list(build_dir.iterdir())[:10]}"
            )

    def test_lambda_code_uses_bundle_dir(self):
        """S-H guard: the CDK Lambda Code asset must contain _shared/lks_items.py.

        When the ``code=`` line in DataProcessingStack is reverted to the raw
        lambda source dir (S-H mutant), the CDK asset hash changes and the
        synthesised asset directory does not contain ``_shared/``.  This test
        synthesises the stack with a known outdir, resolves the Lambda's S3Key
        to its asset directory, and asserts the asset holds ``_shared/lks_items.py``.

        Mutant S-H: ``code=lambda_.Code.from_asset('../services/data_processing/lambda')``
        (raw dir, no _shared/) → asset directory lacks ``_shared/lks_items.py`` → FAILS.
        """
        import shutil
        import tempfile

        try:
            from aws_cdk import App, Environment
            from stacks.data_processing_stack import DataProcessingStack
        except ImportError as exc:
            pytest.skip(f"aws_cdk or DataProcessingStack unavailable: {exc}")

        outdir = tempfile.mkdtemp(prefix="cdk-lks-sh-")
        try:
            env = {"DEPLOYMENT_STAGE": _STAGE}
            app = App(outdir=outdir, context={
                f"cms-{_STAGE}-ui-user-pool-arn": (
                    f"arn:aws:cognito-idp:{_REGION}:{_ACCOUNT}:userpool/dummy"
                ),
            })
            with __import__("unittest.mock", fromlist=["patch"]).patch.dict(os.environ, env):
                DataProcessingStack(
                    app,
                    _STACK_NAME,
                    env=Environment(account=_ACCOUNT, region=_REGION),
                )
            assembly = app.synth()
            tmpl = json.loads(json.dumps(assembly.get_stack_by_name(_STACK_NAME).template))

            # Locate the data-processing Lambda in the template
            lambdas = {k: v for k, v in tmpl.get("Resources", {}).items()
                       if v["Type"] == "AWS::Lambda::Function"}
            data_proc = None
            for _, props in lambdas.items():
                fn_name = _resolve(props.get("Properties", {}).get("FunctionName", ""), tmpl)
                if "data-processing-api" in fn_name:
                    data_proc = props
                    break
            assert data_proc is not None, (
                f"S-H: no data-processing-api Lambda found; available: "
                f"{[_resolve(v.get('Properties', {}).get('FunctionName', ''), tmpl) for v in lambdas.values()]}"
            )

            # The S3Key is "{hash}.zip"; strip .zip to get the asset dir name
            s3_key = data_proc.get("Properties", {}).get("Code", {}).get("S3Key", "")
            assert s3_key, (
                f"S-H: Lambda Code has no S3Key; Code={data_proc.get('Properties', {}).get('Code')!r}"
            )
            asset_hash = s3_key.removesuffix(".zip")
            asset_dir = Path(outdir) / f"asset.{asset_hash}"
            assert asset_dir.is_dir(), (
                f"S-H: CDK asset directory not found: {asset_dir}"
            )
            shared_lks = asset_dir / "_shared" / "lks_items.py"
            assert shared_lks.exists(), (
                f"S-H: _shared/lks_items.py not in Lambda code asset at {asset_dir}; "
                f"mutant S-H reverting code= to raw lambda dir → FAIL"
            )
        finally:
            shutil.rmtree(outdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Prompt 302: CS_PORTAL_CLIENT_ID (issues/2026-12-15-cs-portal-backends-aud-pin)
# ---------------------------------------------------------------------------

def test_api_lambda_cs_portal_client_id_reads_the_platform_key(template):
    """The API Lambda pins connected-services to the CS portal client in /platform/<stage>/auth/clients/cs-portal."""
    for props in _of_type(template, "AWS::Lambda::Function").values():
        if "data-processing-api" in _resolve(props.get("Properties", {}).get("FunctionName", ""), template):
            env = props["Properties"].get("Environment", {}).get("Variables", {})
            ref = env.get("CS_PORTAL_CLIENT_ID")
            assert isinstance(ref, dict) and set(ref) == {"Ref"}, env
            parameter = template["Parameters"][ref["Ref"]]
            assert parameter["Type"] == "AWS::SSM::Parameter::Value<String>"
            assert parameter["Default"] == f"/platform/{_STAGE}/auth/clients/cs-portal", parameter
            return
    pytest.fail("no data-processing-api Lambda in the template")


def test_api_lambda_put_events_limited_to_contract_change_event(template):
    """D12: the model-manifest routes may put only the vehicle-attributes-changed event, on the default bus."""
    contract_path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "shared", "contract",
                                 "platform-contract.json")
    with open(contract_path) as fh:
        change = json.load(fh)["vehicleAttributes"]["changeEvent"]
    stmts = [s for s in _all_iam_statements(template)
             if any(a in ("events:PutEvents", "events:*", "*") for a in _actions_as_strings(s))]
    assert len(stmts) == 1, stmts
    stmt = stmts[0]
    assert stmt["Effect"] == "Allow"
    assert _actions_as_strings(stmt) == ["events:PutEvents"]
    assert _resources_as_strings(stmt, template) == [f"arn:aws:events:{_REGION}:{_ACCOUNT}:event-bus/default"]
    assert stmt.get("Condition") == {"StringEquals": {"events:source": change["source"],
                                                      "events:detail-type": change["detailType"]}}
