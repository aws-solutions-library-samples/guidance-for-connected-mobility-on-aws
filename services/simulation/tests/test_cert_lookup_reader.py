"""W4: cert-lookup reader tests for simulation_api._CERT_LOOKUP_SRC and manage_simulation.sh.

§ D4 of spec 2026-10-03-cms-iot-key-delivery requires one reader (vehicle_cert_fetch)
and one writer (vehicle_cert_store).  Review W4 found two copies:

1. simulation_api._CERT_LOOKUP_SRC reimplements fetch_material inline as a subprocess
   source string.  Renaming a field (e.g. privateKey → private_key) in that string
   passes every existing test, including the parity test, because the parity test only
   compares the two SECRET_FIELDS constants — not whether the subprocess actually
   delegates to fetch_material.

2. manage_simulation.sh reads item['certificatePem'] and item['privateKey'] directly
   from the DynamoDB certificate table, bypassing vehicle_cert_fetch entirely and
   breaking after migration removes plaintext from rows.

Fix (simulation_api): replace the inline JSON in _CERT_LOOKUP_SRC with a call to
   fetch_material() from _shared.vehicle_cert_fetch.

Fix (manage_simulation.sh): replace the inline Python that reads certificatePem /
   privateKey from DynamoDB with code that reads certSecretArn/certificateId (metadata
   only) then calls vehicle_cert_fetch to get the material.

Run (red before W4 fix, green after):
    cd deployment && .venv/bin/python -m pytest -q \\
        ../services/simulation/tests/test_cert_lookup_reader.py
"""
from __future__ import annotations

import ast
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_SIM_SRC = _HERE.parent   # services/simulation


# ─── helpers ───────────────────────────────────────────────────────────────────

def _simulation_api_src() -> str:
    return (_SIM_SRC / "simulation_api.py").read_text()


def _manage_simulation_src() -> str:
    return (_SIM_SRC / "manage_simulation.sh").read_text()


def _extract_cert_lookup_src(api_source: str) -> str:
    """Return the value of the _CERT_LOOKUP_SRC string literal."""
    tree = ast.parse(api_source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "_CERT_LOOKUP_SRC":
                    return ast.literal_eval(node.value)
    pytest.fail("_CERT_LOOKUP_SRC assignment not found in simulation_api.py")


# ─── simulation_api._CERT_LOOKUP_SRC ──────────────────────────────────────────

class TestCertLookupSrcDelegates:
    """W4 (simulation_api): _CERT_LOOKUP_SRC must delegate to vehicle_cert_fetch,
    not inline the JSON contract.

    The surviving mutation 'rename privateKey in the subprocess source' is caught
    only when the subprocess calls fetch_material(), because fetch_material reads
    from the canonical _SECRET_FIELDS defined in vehicle_cert_store.
    """

    @pytest.fixture(scope="class")
    def lookup_src(self) -> str:
        return _extract_cert_lookup_src(_simulation_api_src())

    def test_cert_lookup_src_imports_vehicle_cert_fetch(self, lookup_src):
        assert "vehicle_cert_fetch" in lookup_src, (
            "_CERT_LOOKUP_SRC must import vehicle_cert_fetch and delegate to "
            "fetch_material(); inline JSON copies drift silently when field names "
            "change — rename 'privateKey' in the subprocess source and every test "
            "passes before this fix"
        )

    def test_cert_lookup_src_calls_fetch_material(self, lookup_src):
        assert "fetch_material(" in lookup_src, (
            "_CERT_LOOKUP_SRC must call fetch_material() from vehicle_cert_fetch, "
            "not reimplement it inline"
        )

    def test_cert_lookup_src_does_not_inline_secret_json(self, lookup_src):
        """The subprocess must not reimplement fetch_material's Secrets Manager call.

        Before fix: calls sm.get_secret_value() + json.loads() directly (reimplementation).
        After fix: delegates to fetch_material() which owns that logic.
        """
        assert "get_secret_value(" not in lookup_src, (
            "_CERT_LOOKUP_SRC must not call sm.get_secret_value() directly; "
            "delegate to fetch_material() from vehicle_cert_fetch — it owns the "
            "Secrets Manager call, the certificateId check, and the field names"
        )

    def test_cert_lookup_src_no_dunder_file(self, lookup_src):
        """W1 (review g2-cycle2): _CERT_LOOKUP_SRC must not use __file__.

        __file__ is not defined when Python runs via `python -c`, so any
        fallback that uses it to resolve _shared/ raises NameError, making the
        subprocess fail for every vehicle in local FWE mode.
        After fix: services/ is passed as PYTHONPATH by the parent, so the
        source needs no __file__-based path computation.
        """
        assert "__file__" not in lookup_src, (
            "_CERT_LOOKUP_SRC must not contain __file__; under `python -c` "
            "__file__ is not defined and raises NameError. "
            "The parent computes _services_dir from its own __file__ and passes "
            "it as PYTHONPATH in check_output(env=...) — remove the __file__-based "
            "fallback from the subprocess source."
        )


# ─── manage_simulation.sh ─────────────────────────────────────────────────────

class TestManageSimulationDoesNotReadPlaintext:
    """W4 (manage_simulation.sh): cert-fetching must not read plaintext from DynamoDB.

    Before fix: the inline Python reads item['certificatePem'] and item['privateKey']
    directly from the DynamoDB row.  After migration, those fields are absent — the
    script fails with KeyError on every invocation.
    After fix: reads certSecretArn + certificateId (metadata), calls vehicle_cert_fetch
    to retrieve material from Secrets Manager.
    """

    @pytest.fixture(scope="class")
    def sh_src(self) -> str:
        return _manage_simulation_src()

    def test_does_not_read_certificate_pem_from_dynamodb_row(self, sh_src):
        assert "item['certificatePem']" not in sh_src and \
               'item["certificatePem"]' not in sh_src, (
            "manage_simulation.sh must not read certificatePem from the DynamoDB row; "
            "after migration that field is absent — use vehicle_cert_fetch to read "
            "from Secrets Manager instead"
        )

    def test_does_not_read_private_key_from_dynamodb_row(self, sh_src):
        assert "item['privateKey']" not in sh_src and \
               'item["privateKey"]' not in sh_src, (
            "manage_simulation.sh must not read privateKey from the DynamoDB row; "
            "after migration that field is absent — use vehicle_cert_fetch to read "
            "from Secrets Manager instead"
        )

    def test_does_not_hardcode_cms_dev_table_name(self, sh_src):
        assert "'cms-dev-storage-vehicle-certificates'" not in sh_src and \
               '"cms-dev-storage-vehicle-certificates"' not in sh_src, (
            "manage_simulation.sh hardcodes 'cms-dev-storage-vehicle-certificates'; "
            "table name must be stage-parameterised (e.g. cms-$STAGE-storage-...)"
        )



# ─── W1: behavioural test: _CERT_LOOKUP_SRC runs correctly from both dirs ─────

class TestCertLookupSrcBehavesFromBothWorkingDirs:
    """W1 (review g2-cycle2): the subprocess source must succeed when cwd is
    services/simulation/ (local FWE mode) AND when cwd is a container-shaped
    /app directory.

    Before fix: the ImportError fallback used __file__ which is not defined
    under `python -c`, so the local cwd always failed with NameError.
    After fix: PYTHONPATH is set by the parent; _shared resolves in both cases.

    Each invocation uses a fake boto3 that returns pre-seeded DynamoDB and
    Secrets Manager responses, so no AWS credentials are needed.
    """

    @pytest.fixture(scope="class")
    def lookup_src(self) -> str:
        return _extract_cert_lookup_src(_simulation_api_src())

    @pytest.fixture(scope="class")
    def fake_boto3_pkg(self, tmp_path_factory) -> Path:
        """Build a minimal fake boto3 package under a tmp dir.

        The fake:
          - boto3.Session(...).resource('dynamodb').Table(...).get_item()
            returns an Item with vehicleId + certSecretArn + certificateId.
          - boto3.Session(...).client('secretsmanager').get_secret_value()
            returns a JSON SecretString with certificateId, certificatePem,
            privateKey.
        """
        pkg = tmp_path_factory.mktemp("fake_boto3_pkg")
        boto3_dir = pkg / "boto3"
        boto3_dir.mkdir()
        (boto3_dir / "__init__.py").write_text("")

        # botocore stub for exceptions
        botocore_dir = pkg / "botocore"
        botocore_dir.mkdir()
        exc_dir = botocore_dir / "exceptions.py"
        exc_dir.write_text(
            "class ClientError(Exception):\n"
            "    def __init__(self, error_response, operation_name):\n"
            "        self.response = error_response\n"
            "        super().__init__(str(error_response))\n"
        )
        (botocore_dir / "__init__.py").write_text("")

        _PEM = "-----BEGIN CERTIF" "ICATE-----\nFAKE\n-----END CERTIF" "ICATE-----\n"
        _KEY = "-----BEGIN RSA PRIV" "ATE KEY-----\nFAKE\n-----END RSA PRIV" "ATE KEY-----\n"
        _CERT_ID = "abc12345def67890abc12345def67890abc12345"

        import json as _json
        secret_val = _json.dumps({
            "certificateId": _CERT_ID,
            "certificatePem": _PEM,
            "privateKey": _KEY,
        })

        (boto3_dir / "session.py").write_text(
            "import json as _json\n"
            "\n"
            f"_CERT_ID = {_CERT_ID!r}\n"
            f"_SECRET_VAL = {secret_val!r}\n"
            "\n"
            "class _DDBItem:\n"
            "    def get_item(self, **_kw):\n"
            "        return {'Item': {'vehicleId': 'VEH-TEST', 'certSecretArn':\n"
            "                         'arn:aws:secretsmanager:r:a:secret:x', 'certificateId': _CERT_ID}}\n"
            "    def scan(self, **_kw):\n"
            "        return {'Items': [{'vehicleId': 'VEH-TEST', 'certSecretArn':\n"
            "                            'arn:aws:secretsmanager:r:a:secret:x', 'certificateId': _CERT_ID}]}\n"
            "\n"
            "class _DDB:\n"
            "    def Table(self, _name): return _DDBItem()\n"
            "\n"
            "class _SM:\n"
            "    def get_secret_value(self, **_kw):\n"
            "        return {'SecretString': _SECRET_VAL}\n"
            "\n"
            "class Session:\n"
            "    def __init__(self, region_name=None): pass\n"
            "    def resource(self, svc, **_kw):\n"
            "        assert svc == 'dynamodb'\n"
            "        return _DDB()\n"
            "    def client(self, svc, **_kw):\n"
            "        assert svc == 'secretsmanager'\n"
            "        return _SM()\n"
        )
        (boto3_dir / "__init__.py").write_text(
            "from .session import Session\n"
        )
        return pkg

    def _run_lookup(
        self, lookup_src: str, cwd: str, extra_pythonpath: str, fake_pkg: Path
    ) -> "subprocess.CompletedProcess":
        import subprocess
        import sys as _sys

        _CERT_ID = "abc12345def67890abc12345def67890abc12345"
        env = {
            **os.environ,
            "PYTHONPATH": str(fake_pkg) + os.pathsep + extra_pythonpath,
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        return subprocess.run(
            [
                _sys.executable, "-c", lookup_src,
                "us-west-2", "staging", "VEH-TEST", "VIN-TEST",
            ],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
        )

    def test_lookup_src_works_from_services_simulation_cwd(
        self, lookup_src, fake_boto3_pkg
    ):
        """W1: _CERT_LOOKUP_SRC must succeed when cwd is services/simulation/.

        Before fix: NameError: name '__file__' is not defined.
        After fix: PYTHONPATH includes services/ → from _shared.vehicle_cert_fetch
        resolves correctly.
        """
        import json as _json
        # The services/ directory (parent of simulation/) must be on PYTHONPATH
        # so that _shared resolves.  This mirrors what simulation_api.py now does.
        services_dir = str(_SIM_SRC.parent)
        result = self._run_lookup(
            lookup_src, cwd=str(_SIM_SRC),
            extra_pythonpath=services_dir, fake_pkg=fake_boto3_pkg
        )
        assert result.returncode == 0, (
            "W1: _CERT_LOOKUP_SRC failed from services/simulation/ cwd.\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}\n\n"
            "Fix: set PYTHONPATH=services/ in check_output(env=...) so "
            "__file__-based fallback is not needed — see decisions.md W1 ruling."
        )
        data = _json.loads(result.stdout.strip())
        assert "cert" in data and "key" in data, (
            f"Expected cert+key in output, got: {data}"
        )

    def test_lookup_src_works_from_image_layout_cwd(
        self, lookup_src, fake_boto3_pkg, tmp_path
    ):
        """W1: _CERT_LOOKUP_SRC must succeed from a container-shaped /app cwd.

        In the container WORKDIR=/app and _shared/ is at /app/_shared/.  The
        PYTHONPATH injected by the parent points to services/ (the repo layout),
        but the fake boto3 is prepended, so the import resolves via PYTHONPATH.
        """
        import json as _json
        import shutil

        app_dir = tmp_path / "app"
        app_dir.mkdir()
        shutil.copytree(
            _SIM_SRC.parent / "_shared",
            app_dir / "_shared",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "tests"),
        )
        result = self._run_lookup(
            lookup_src, cwd=str(app_dir),
            extra_pythonpath=str(app_dir), fake_pkg=fake_boto3_pkg
        )
        assert result.returncode == 0, (
            "W1: _CERT_LOOKUP_SRC failed from image-layout /app cwd.\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )
        data = _json.loads(result.stdout.strip())
        assert "cert" in data and "key" in data



# ─── W3(b): parent env= and _services_dir computation ────────────────────────

class TestCertLookupSrcParentEnvInjection:
    """W3(b) (review g2-cycle3): the parent's _services_dir and env= in check_output
    must be tested directly.

    The existing tests in TestCertLookupSrcBehavesFromBothWorkingDirs call
    _run_lookup with extra_pythonpath set explicitly — they test the child source
    but not the parent's code.  Mutations to _services_dir (one dirname) or
    env= (dropped) survive every existing test (review g2-cycle3 W3b).

    This test calls SimulationManager._start_fwe_containers with mocked
    subprocess/AWS so the actual check_output(env=...) line in simulation_api.py
    runs.  The captured kwargs are asserted for:
    - env= present (catches 'drop env=' mutation)
    - services/ on PYTHONPATH (catches 'one dirname for _services_dir' mutation)

    Mutations run against /tmp/2026-10-03-cms-iot-key-delivery-fix3-a (git archive):
    - Drop env= kwarg → env absent → caught by test_check_output_passes_env_with_services_dir
    - One dirname for _services_dir → services/simulation/ not services/ → caught by same
    """

    @staticmethod
    def _load_simulation_api():
        """Import simulation_api.py with Flask mocked (not installed in deployment venv)."""
        import importlib.util
        import sys
        from unittest.mock import MagicMock

        # Flask is not in the deployment venv; mock it so top-level imports succeed.
        for mod_name in ("flask", "flask_cors"):
            if mod_name not in sys.modules:
                sys.modules[mod_name] = MagicMock()
        sys.modules["flask_cors"].CORS = MagicMock(return_value=None)

        spec = importlib.util.spec_from_file_location(
            "_sim_api_w3b", str(_SIM_SRC / "simulation_api.py")
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_check_output_passes_env_with_services_dir(self):
        """The parent's check_output for cert lookup must pass env= with services/ on PYTHONPATH.

        Catches two mutations:
        - Drop env= from check_output → cert_kwargs.get('env') is None → assertion fails
        - One dirname for _services_dir → PYTHONPATH=services/simulation/ (no _shared) → assertion fails

        Both mutations were confirmed in the /tmp/2026-10-03-cms-iot-key-delivery-fix3-a
        archive: each causes this test to fail while the rest of the suite is unaffected.
        """
        import json as _json
        import os
        from unittest.mock import MagicMock, patch

        sim_mod = self._load_simulation_api()
        mgr = sim_mod.SimulationManager()

        check_output_calls = []

        def _mock_check_output(args, **kwargs):
            if len(args) > 1 and args[1] == "-c":
                # Cert-lookup child process invocation — capture for assertion.
                check_output_calls.append(kwargs)
                return _json.dumps({"cert": "FAKE", "key": "FAKE", "thing": "VIN-TEST"})
            # AWS IoT describe-endpoint call
            return "iot.example.amazonaws.com"

        def _mock_run(args, **kwargs):
            m = MagicMock()
            m.returncode = 0
            m.stderr = ""
            # docker exec <container> ss -tn → IoT Core connectivity check
            if "ss" in args and "-tn" in args:
                m.stdout = "8883"  # makes all_connected=True on first attempt
            # docker exec <container> cat /proc/net/can/rcvlist_all → decoder manifest check
            elif "cat" in args and "/proc/net/can" in str(args):
                m.stdout = "vcan"  # makes all_ready=True on first attempt
            else:
                m.stdout = ""
            return m

        config = {"vehicles": [{"vehicleId": "VEH-TEST", "vin": "VIN-TEST"}]}

        with patch.object(mgr, "_resolve_vehicle_vins", return_value=config["vehicles"]):
            with patch.object(mgr, "_assign_campaigns"):
                with patch.object(mgr, "_log"):
                    with patch.object(
                        sim_mod.subprocess, "check_output", side_effect=_mock_check_output
                    ):
                        with patch.object(
                            sim_mod.subprocess, "run", side_effect=_mock_run
                        ):
                            try:
                                mgr._start_fwe_containers(config)
                            except Exception:
                                pass  # Docker failures after cert lookup are expected

        assert check_output_calls, (
            "W3b: check_output was never called with the cert lookup source. "
            "The test may not have reached the cert lookup code path — "
            "check that _start_fwe_containers is not short-circuiting early."
        )

        cert_kwargs = check_output_calls[0]

        env = cert_kwargs.get("env")
        assert env is not None, (
            "W3b mutation-catch: env= must be passed to check_output for cert lookup. "
            "Dropping env= means the child subprocess has no PYTHONPATH for _shared; "
            "from cwd=services/simulation every FWE vehicle fails with ImportError."
        )

        pythonpath = env.get("PYTHONPATH", "")
        services_dir = os.path.dirname(
            os.path.dirname(os.path.abspath(str(_SIM_SRC / "simulation_api.py")))
        )
        pp_entries = pythonpath.split(os.pathsep)
        assert services_dir in pp_entries, (
            f"W3b mutation-catch: services/ ({services_dir!r}) must be an exact PYTHONPATH "
            f"entry. One dirname for _services_dir gives services/simulation/ which is a "
            f"different entry that does not contain _shared/vehicle_cert_fetch.py. "
            f"PYTHONPATH entries: {pp_entries!r}"
        )
