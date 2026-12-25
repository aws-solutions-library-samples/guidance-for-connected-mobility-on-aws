#!/usr/bin/env python3
"""Unit tests for ``stacks._sim_image_config`` (simulation image resolver).

Verifies the published-image reference resolution + the anti-empty guard +
mode selection for the spec
``.kiro/specs/2026-06-16-cms-sim-images-codebuild-ecr/spec.md``.

Stdlib-only (``unittest``) — mirrors the project convention in
``test_bucket_retain_aspect.py`` / ``test_preflight_global_namespace.py``.
The resolver is pure (no CDK), so this runs without the venv.

Run from ``deployment/``::

    python3 scripts/test_sim_image_resolution.py
"""
from __future__ import annotations

import os
import sys
import unittest

# Make ``deployment/`` importable so ``stacks._sim_image_config`` resolves
# regardless of cwd. Mirrors test_bucket_retain_aspect.py.
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEPLOYMENT_DIR = os.path.dirname(SCRIPT_DIR)
sys.path.insert(0, DEPLOYMENT_DIR)

from stacks._sim_image_config import (  # noqa: E402
    DEFAULT_PUBLIC_ECR_REGISTRY,
    ENV_ALLOW_STALE,
    FWE_AGENT_IMAGE_NAME,
    SIM_IMAGE_BUILDS,
    SIM_IMAGE_CONTEXT_ROOT,
    SIM_IMAGE_MODE_ASSET,
    SIM_IMAGE_MODE_PUBLISHED,
    SIM_IMAGE_VERSION,
    SIM_SERVICE_IMAGE_NAME,
    _context_source_repo_paths,
    _repo_root,
    assert_published_image_fresh,
    check_published_image_provenance,
    dockerfile_copy_sources,
    get_sim_image_mode,
    resolve_sim_image_ref,
    sim_image_source_paths,
)

# Patch target for module-level constants (Guard 2 tests).
_MOD = "stacks._sim_image_config"


class ResolveSimImageRefTest(unittest.TestCase):
    def test_published_default_url_sim_service(self) -> None:
        ref = resolve_sim_image_ref(SIM_SERVICE_IMAGE_NAME, {})
        self.assertEqual(
            ref, f"{DEFAULT_PUBLIC_ECR_REGISTRY}/cms-sim-service:{SIM_IMAGE_VERSION}"
        )

    def test_published_default_url_fwe_agent(self) -> None:
        ref = resolve_sim_image_ref(FWE_AGENT_IMAGE_NAME, {})
        self.assertEqual(
            ref, f"{DEFAULT_PUBLIC_ECR_REGISTRY}/cms-fwe-agent:{SIM_IMAGE_VERSION}"
        )

    def test_env_override_registry_and_tag(self) -> None:
        env = {
            "PUBLIC_ECR_REGISTRY": "123456789012.dkr.ecr.us-west-2.amazonaws.com/myrepo",
            "PUBLIC_ECR_TAG": "v9.9.9-feature",
        }
        ref = resolve_sim_image_ref(SIM_SERVICE_IMAGE_NAME, env)
        self.assertEqual(
            ref,
            "123456789012.dkr.ecr.us-west-2.amazonaws.com/myrepo/cms-sim-service:v9.9.9-feature",
        )

    def test_trailing_slash_on_registry_normalized(self) -> None:
        env = {"PUBLIC_ECR_REGISTRY": "public.ecr.aws/example/"}
        ref = resolve_sim_image_ref(SIM_SERVICE_IMAGE_NAME, env)
        self.assertEqual(
            ref, f"public.ecr.aws/example/cms-sim-service:{SIM_IMAGE_VERSION}"
        )

    def test_empty_registry_raises(self) -> None:
        with self.assertRaises(ValueError):
            resolve_sim_image_ref(SIM_SERVICE_IMAGE_NAME, {"PUBLIC_ECR_REGISTRY": ""})

    def test_whitespace_tag_raises(self) -> None:
        with self.assertRaises(ValueError):
            resolve_sim_image_ref(SIM_SERVICE_IMAGE_NAME, {"PUBLIC_ECR_TAG": "   "})

    def test_empty_image_name_raises(self) -> None:
        with self.assertRaises(ValueError):
            resolve_sim_image_ref("", {})


class GetSimImageModeTest(unittest.TestCase):
    def test_default_is_published(self) -> None:
        self.assertEqual(get_sim_image_mode({}), SIM_IMAGE_MODE_PUBLISHED)

    def test_asset_mode_honored(self) -> None:
        self.assertEqual(
            get_sim_image_mode({"SIM_IMAGE_MODE": "asset"}), SIM_IMAGE_MODE_ASSET
        )

    def test_invalid_mode_raises(self) -> None:
        with self.assertRaises(ValueError):
            get_sim_image_mode({"SIM_IMAGE_MODE": "bogus"})


# NOTE: the ``if __name__ == "__main__"`` block deliberately lives at the END of
# this file. It previously sat here, above TestPerImageModeOverride, so the
# documented ``python3 scripts/test_sim_image_resolution.py`` invocation ran only
# the first two classes and silently skipped every class appended later. pytest
# was unaffected (it imports rather than executes as __main__), which is why the
# gap went unnoticed. Keep new test classes above that block.


class TestPerImageModeOverride(unittest.TestCase):
    """``SIM_IMAGE_MODE_<IMAGE>`` overrides the global ``SIM_IMAGE_MODE``.

    Added 2026-08-04 for spec ``2026-08-04-cms-vehicle-trip-lifecycle-split``
    Group 5. The two simulation images have wildly different build costs —
    ``cms-sim-service`` is Python and builds in seconds, ``cms-fwe-agent``
    compiles aws-iot-fleetwise-edge plus the AWS SDK for C++ from source and
    takes tens of minutes. Without a per-image override the only choices are a
    long rebuild of an unchanged image, or an all-``published`` deploy that
    silently ships a *stale* sim-service while appearing to deploy new code.
    Both are wrong; this override is what makes a fast loop also a truthful one.
    """

    def test_per_image_override_wins_over_global(self):
        env = {
            "SIM_IMAGE_MODE": "asset",
            "SIM_IMAGE_MODE_CMS_FWE_AGENT": "published",
        }
        # The unchanged C++ image stays published...
        self.assertEqual(
            get_sim_image_mode(env, FWE_AGENT_IMAGE_NAME), "published",
            "per-image override must win over the global mode",
        )
        # ...while the image carrying new Python code builds from source.
        self.assertEqual(
            get_sim_image_mode(env, SIM_SERVICE_IMAGE_NAME), "asset",
            "images without an override must follow the global mode",
        )

    def test_global_applies_when_no_override_present(self):
        env = {"SIM_IMAGE_MODE": "asset"}
        for name in (FWE_AGENT_IMAGE_NAME, SIM_SERVICE_IMAGE_NAME):
            self.assertEqual(get_sim_image_mode(env, name), "asset")

    def test_default_still_published_with_image_name(self):
        self.assertEqual(get_sim_image_mode({}, FWE_AGENT_IMAGE_NAME), "published")

    def test_backward_compatible_without_image_name(self):
        """Existing single-argument callers keep working unchanged."""
        self.assertEqual(get_sim_image_mode({"SIM_IMAGE_MODE": "asset"}), "asset")
        self.assertEqual(get_sim_image_mode({}), "published")

    def test_image_name_dashes_map_to_underscores(self):
        # cms-sim-service -> SIM_IMAGE_MODE_CMS_SIM_SERVICE
        env = {"SIM_IMAGE_MODE_CMS_SIM_SERVICE": "asset"}
        self.assertEqual(get_sim_image_mode(env, SIM_SERVICE_IMAGE_NAME), "asset")
        self.assertEqual(get_sim_image_mode(env, FWE_AGENT_IMAGE_NAME), "published")

    def test_invalid_per_image_value_fails_loudly_and_names_the_var(self):
        env = {"SIM_IMAGE_MODE_CMS_FWE_AGENT": "publish"}  # typo
        with self.assertRaises(ValueError) as ctx:
            get_sim_image_mode(env, FWE_AGENT_IMAGE_NAME)
        msg = str(ctx.exception)
        self.assertIn("SIM_IMAGE_MODE_CMS_FWE_AGENT", msg,
                      "error must name the per-image var, not the global one, "
                      "or the operator edits the wrong setting")

    def test_invalid_global_still_names_the_global_var(self):
        with self.assertRaises(ValueError) as ctx:
            get_sim_image_mode({"SIM_IMAGE_MODE": "nope"}, FWE_AGENT_IMAGE_NAME)
        self.assertIn("SIM_IMAGE_MODE=", str(ctx.exception))

    def test_empty_per_image_value_is_rejected_not_silently_ignored(self):
        """An explicitly blank override must fail, not fall through to global.

        Same doctrine as ``resolve_sim_image_ref``'s anti-empty guard: a blank
        value is an operator mistake and must not silently select a build path.
        """
        env = {"SIM_IMAGE_MODE": "asset", "SIM_IMAGE_MODE_CMS_FWE_AGENT": "   "}
        with self.assertRaises(ValueError):
            get_sim_image_mode(env, FWE_AGENT_IMAGE_NAME)


class PublishedImageProvenanceTest(unittest.TestCase):
    """Guard 2 — issues/2026-08-19-cms-vehicle-ecu-presence-not-resident/.

    The regression these pin: ``published`` mode deployed a pinned tag whose
    images predated the simulation source, so the sidecar ran code with no
    presence loop while the deploy reported success.
    """

    def _git(self, root, *args: str) -> str:
        import subprocess

        proc = subprocess.run(
            [
                "git",
                "-c", "user.email=test@example.com",
                "-c", "user.name=test",
                "-c", "commit.gpgsign=false",
                *args,
            ],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    def _repo_with_commit(self, tmp):
        """Init a throwaway repo shaped like the real build contexts and commit it.

        The Dockerfiles mirror the real ones: a continuation line, the
        ``_shared/`` overlay, a context file copied by the fwe Dockerfile and a
        ``--from`` copy that must not be read as a context source.
        """
        from pathlib import Path

        root = Path(tmp)
        sim = root / "services" / "simulation"
        shared = root / "services" / "_shared"
        (sim / "fwe_patches").mkdir(parents=True)
        shared.mkdir(parents=True)
        (sim / "Dockerfile").write_text(
            "FROM python:3.13-slim\n"
            "COPY requirements.txt .\n"
            "COPY realtime_telemetry_simulator.py \\\n"
            "     routine_sims.py ./\n"
            "# _shared/ is staged in from services/_shared/\n"
            "COPY _shared/ ./_shared/\n"
        )
        (sim / "Dockerfile.fwe").write_text(
            "FROM ubuntu:22.04 AS builder\n"
            "COPY fwe_patches/0004.patch /tmp/\n"
            "FROM ubuntu:22.04\n"
            "COPY --from=builder /build/fwe /usr/bin/\n"
        )
        (sim / ".dockerignore").write_text("__pycache__\n")
        (sim / "requirements.txt").write_text("flask\n")
        (sim / "realtime_telemetry_simulator.py").write_text("print('v1')\n")
        (sim / "routine_sims.py").write_text("ROUTINES = {}\n")
        (sim / "README.md").write_text("not copied into any image\n")
        (sim / "fwe_patches" / "0004.patch").write_text("--- a\n+++ b\n")
        (shared / "routine_catalog.py").write_text("SAFETY_CLASS = {}\n")
        self._git(root, "init", "-q")
        self._git(root, "add", "-A")
        self._git(root, "commit", "-q", "-m", "initial")
        return root, self._git(root, "rev-parse", "HEAD")

    def _drift_after_edit(self, relpath: str, content: str) -> list[str]:
        """Commit the repo, edit one file, return the drift the gate reports."""
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root, sha = self._repo_with_commit(tmp)
            (root / relpath).write_text(content)
            with mock.patch(_MOD + ".SIM_IMAGE_SOURCE_COMMIT", sha):
                drifted, reason = check_published_image_provenance({}, repo_root=root)
        self.assertIsNone(reason)
        return drifted

    def test_shared_change_is_drift(self) -> None:
        """issues/2026-11-10-sim-image-provenance-misses-shared/: the sim-service
        image copies services/_shared/, so a change there makes the image stale."""
        drifted = self._drift_after_edit(
            "services/_shared/routine_catalog.py", "SAFETY_CLASS = {'x': 1}\n"
        )
        self.assertEqual(drifted, ["services/_shared/routine_catalog.py"])

    def test_fwe_patch_change_is_drift(self) -> None:
        drifted = self._drift_after_edit(
            "services/simulation/fwe_patches/0004.patch", "--- a\n+++ c\n"
        )
        self.assertEqual(drifted, ["services/simulation/fwe_patches/0004.patch"])

    def test_dockerfile_change_is_drift(self) -> None:
        drifted = self._drift_after_edit(
            "services/simulation/Dockerfile.fwe",
            "FROM ubuntu:24.04 AS builder\nCOPY fwe_patches/0004.patch /tmp/\n",
        )
        self.assertEqual(drifted, ["services/simulation/Dockerfile.fwe"])

    def test_file_on_a_continuation_line_is_drift(self) -> None:
        drifted = self._drift_after_edit(
            "services/simulation/routine_sims.py", "ROUTINES = {'a': 1}\n"
        )
        self.assertEqual(drifted, ["services/simulation/routine_sims.py"])

    def test_file_no_dockerfile_copies_is_not_drift(self) -> None:
        """The watch follows the Dockerfiles: a file neither image copies does
        not make the published images stale."""
        drifted = self._drift_after_edit(
            "services/simulation/README.md", "edited\n"
        )
        self.assertEqual(drifted, [])

    def test_in_sync_reports_no_drift(self) -> None:
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root, sha = self._repo_with_commit(tmp)
            with mock.patch(_MOD + ".SIM_IMAGE_SOURCE_COMMIT", sha):
                drifted, reason = check_published_image_provenance({}, repo_root=root)
        self.assertEqual(drifted, [])
        self.assertIsNone(reason)

    def test_drift_is_detected_and_fails_closed(self) -> None:
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root, sha = self._repo_with_commit(tmp)
            # Simulate source moving ahead of the published image.
            (root / "services" / "simulation" / "realtime_telemetry_simulator.py").write_text(
                "print('v2 — presence loop added')\n"
            )
            with mock.patch(_MOD + ".SIM_IMAGE_SOURCE_COMMIT", sha):
                drifted, reason = check_published_image_provenance({}, repo_root=root)
                self.assertIsNone(reason)
                self.assertIn(
                    "services/simulation/realtime_telemetry_simulator.py", drifted
                )
                with self.assertRaises(ValueError) as ctx:
                    assert_published_image_fresh(
                        SIM_SERVICE_IMAGE_NAME, {}, repo_root=root
                    )
        msg = str(ctx.exception)
        # The message must be actionable: name both escapes.
        self.assertIn(f"SIM_IMAGE_MODE={SIM_IMAGE_MODE_ASSET}", msg)
        self.assertIn("publish-public-ecr", msg)
        self.assertIn("STALE", msg)

    def test_allow_stale_escape_permits_drift(self) -> None:
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root, sha = self._repo_with_commit(tmp)
            (root / "services" / "simulation" / "realtime_telemetry_simulator.py").write_text(
                "print('v2')\n"
            )
            with mock.patch(_MOD + ".SIM_IMAGE_SOURCE_COMMIT", sha):
                # Must NOT raise.
                assert_published_image_fresh(
                    SIM_SERVICE_IMAGE_NAME,
                    {ENV_ALLOW_STALE: "1"},
                    repo_root=root,
                )

    def test_no_git_metadata_degrades_to_warning(self) -> None:
        """The fresh-customer path is a release archive with no .git.

        This MUST allow the synth — failing here would break the only consumer
        published mode exists to serve.
        """
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drifted, reason = check_published_image_provenance({}, repo_root=root)
            self.assertEqual(drifted, [])
            self.assertIsNotNone(reason)
            self.assertIn("no git metadata", reason)
            # And the assertion helper must not raise.
            assert_published_image_fresh(SIM_SERVICE_IMAGE_NAME, {}, repo_root=root)

    def test_unknown_commit_degrades_to_warning(self) -> None:
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root, _sha = self._repo_with_commit(tmp)
            with mock.patch(_MOD + ".SIM_IMAGE_SOURCE_COMMIT", "0" * 40):
                drifted, reason = check_published_image_provenance({}, repo_root=root)
                self.assertEqual(drifted, [])
                self.assertIsNotNone(reason)
                assert_published_image_fresh(
                    SIM_SERVICE_IMAGE_NAME, {}, repo_root=root
                )

    def test_explicit_tag_override_is_undeterminable(self) -> None:
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root, sha = self._repo_with_commit(tmp)
            with mock.patch(_MOD + ".SIM_IMAGE_SOURCE_COMMIT", sha):
                drifted, reason = check_published_image_provenance(
                    {"PUBLIC_ECR_TAG": "v9.9.9"}, repo_root=root
                )
        self.assertEqual(drifted, [])
        self.assertIn("overrides the pinned", reason)

    def test_unset_source_commit_degrades_to_warning(self) -> None:
        from unittest import mock

        with mock.patch(_MOD + ".SIM_IMAGE_SOURCE_COMMIT", "  "):
            drifted, reason = check_published_image_provenance({})
        self.assertEqual(drifted, [])
        self.assertIn("unset", reason)

    def test_real_repo_is_in_sync_after_republish(self) -> None:
        """Ground truth: this checkout matches the pinned image.

        Pre-republish this asserted the opposite (16 drifted files against
        v0.2.8's publish commit) and passed — which is how the bug was measured.
        Inverted 2026-08-19 when v0.2.9 was published from a918ce35. If this
        starts failing, simulation source has moved ahead of the pinned image
        again: republish and bump both constants, or deploy with
        SIM_IMAGE_MODE=asset.
        """
        drifted, reason = check_published_image_provenance({})
        if reason is not None:
            self.skipTest(f"provenance undeterminable here: {reason}")
        self.assertEqual(
            drifted,
            [],
            "simulation source has drifted ahead of the pinned published image",
        )


class DockerfileCopySourcesTest(unittest.TestCase):
    """The COPY/ADD parser that the watched paths are derived from."""

    def test_continuation_lines_are_joined(self) -> None:
        text = "COPY a.py b.py \\\n     c.py ./\n"
        self.assertEqual(dockerfile_copy_sources(text), ["a.py", "b.py", "c.py"])

    def test_comment_inside_a_continuation_is_ignored(self) -> None:
        text = "COPY a.py \\\n# note\n     b.py ./\n"
        self.assertEqual(dockerfile_copy_sources(text), ["a.py", "b.py"])

    def test_copy_from_another_stage_is_not_a_context_source(self) -> None:
        text = (
            "COPY --from=builder /build/x /usr/bin/\n"
            "COPY fwe_patches/p.patch /tmp/\n"
        )
        self.assertEqual(dockerfile_copy_sources(text), ["fwe_patches/p.patch"])

    def test_flags_json_form_and_add_are_read(self) -> None:
        text = (
            "copy --chown=app:app --link can/ ./can/\n"
            'COPY ["a b.py", "c.py", "/app/"]\n'
            "ADD https://example.com/x.tgz /tmp/\n"
            "ADD vendor.tgz /opt/\n"
        )
        self.assertEqual(
            dockerfile_copy_sources(text), ["can/", "a b.py", "c.py", "vendor.tgz"]
        )

    def test_unreadable_instruction_raises(self) -> None:
        for text in ('COPY ["a.py", \n', "COPY only-one-arg\n"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                dockerfile_copy_sources(text)

    def test_unreadable_dockerfile_falls_back_to_the_whole_context(self) -> None:
        """Missing or unparseable Dockerfiles over-report drift, never hide it."""
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / SIM_IMAGE_CONTEXT_ROOT).mkdir(parents=True)
            (root / SIM_IMAGE_CONTEXT_ROOT / "Dockerfile").write_text('COPY ["x",\n')
            # Dockerfile.fwe is absent.
            watched = sim_image_source_paths(root)
        self.assertIn(SIM_IMAGE_CONTEXT_ROOT, watched)
        self.assertIn("services/_shared", watched)


class RealDockerfilesAreWatchedTest(unittest.TestCase):
    """Every path the real Dockerfiles copy is watched by the provenance gate
    and exists in git.

    A path that maps to nothing git tracks is a path the gate cannot see: most
    likely a new build-context overlay (like ``_shared/`` from
    ``services/_shared``) staged by ``stage_ecr_resources.sh`` but missing from
    ``SIM_IMAGE_BUILDS``. issues/2026-11-10-sim-image-provenance-misses-shared/.
    """

    @classmethod
    def setUpClass(cls) -> None:
        import shutil

        cls.root = _repo_root()
        if shutil.which("git") is None or not (cls.root / ".git").exists():
            raise unittest.SkipTest("needs a git checkout")
        cls.watched = set(sim_image_source_paths())

    def _tracked(self, pathspec: str) -> bool:
        import subprocess

        proc = subprocess.run(
            ["git", "ls-files", "--", pathspec],
            cwd=str(self.root), capture_output=True, text=True, check=True,
        )
        return bool(proc.stdout.strip())

    def test_every_copied_path_is_watched_and_tracked(self) -> None:
        import re

        for _image, dockerfile, overlays in SIM_IMAGE_BUILDS:
            text = (self.root / dockerfile).read_text(encoding="utf-8")
            sources = dockerfile_copy_sources(text)
            # Cross-check the parser with a line regex: the first source of
            # every context COPY/ADD line must be among the parsed sources.
            for line in text.splitlines():
                m = re.match(r"\s*(?:COPY|ADD)\s+(.*)", line, re.IGNORECASE)
                if not m or "--from" in m.group(1):
                    continue
                tokens = [t for t in m.group(1).rstrip("\\").split()
                          if not t.startswith("--")]
                self.assertIn(tokens[0].strip('[",'), sources,
                              f"{dockerfile}: parser missed {line.strip()!r}")
            for source in sources:
                for path in _context_source_repo_paths(source, overlays):
                    self.assertIn(path, self.watched,
                                  f"{dockerfile} copies {source!r} but {path} is not watched")
                    self.assertTrue(
                        self._tracked(path),
                        f"{dockerfile} copies {source!r}, which maps to {path}, but git "
                        "tracks nothing there. Is a build-context overlay missing from "
                        "SIM_IMAGE_BUILDS?",
                    )

    def test_every_watched_path_is_tracked(self) -> None:
        for path in sorted(self.watched):
            self.assertTrue(self._tracked(path), f"watched path {path} matches no tracked file")

    def test_shared_overlay_fwe_patches_and_dockerfiles_are_watched(self) -> None:
        for path in (
            "services/_shared",
            "services/simulation/Dockerfile",
            "services/simulation/Dockerfile.fwe",
            "services/simulation/routine_sims.py",  # on a continuation line
        ):
            self.assertIn(path, self.watched)
        self.assertTrue(
            any(p.startswith("services/simulation/fwe_patches/") for p in self.watched),
            "Dockerfile.fwe copies its ISO-TP patch from fwe_patches/",
        )
        # Derived from the Dockerfiles, not the whole-context fallback.
        self.assertNotIn(SIM_IMAGE_CONTEXT_ROOT, self.watched)


if __name__ == "__main__":
    unittest.main()
