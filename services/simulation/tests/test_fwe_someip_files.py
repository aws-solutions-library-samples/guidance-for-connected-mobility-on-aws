"""Guards for the SOME/IP files the CMS agent image carries (spec 2026-12-02-fwe-edge-interfaces, D7).

- fwe_someip/cms-fwe-launcher.sh: starts the simulator in the background, then execs the agent
  with the same arguments; the simulator (vsomeip's routing host) is restarted when it exits;
  CMS_SOMEIP_SIM=false starts the agent alone.
- fwe_someip/cms_someip_sim.py: the documented value pattern, the example interface's signal
  names and types, and stop() on the way out.
- fwe_someip/vsomeip.conf (installed as /usr/share/cms-someip/vsomeip.json): local-only (no unicast address or services, service discovery off), so
  cars on one HOST-network host can't see each other's SOME/IP traffic; the simulator is the routing
  host (with SD off, local events reach the agent only then).
- fwe_someip/commonapi.ini: the SOME/IP binding.
- fwe_build/check_someip_pins.sh: passes on the reviewed pins and fails on a changed version, a
  changed commit, or an extra ref (a branch with the tag's name), using a fake `git`.

    python3 -m pytest services/simulation/tests/test_fwe_someip_files.py -v
"""
from __future__ import annotations

import configparser
import importlib.util
import json
import os
import signal
import stat
import subprocess
import time
from pathlib import Path

import pytest

_SIM = Path(__file__).resolve().parents[1]
_LAUNCHER = _SIM / "fwe_someip" / "cms-fwe-launcher.sh"
_SIM_SCRIPT = _SIM / "fwe_someip" / "cms_someip_sim.py"
_VSOMEIP = _SIM / "fwe_someip" / "vsomeip.conf"
_COMMONAPI = _SIM / "fwe_someip" / "commonapi.ini"
_PINS = _SIM / "fwe_build" / "check_someip_pins.sh"


def _load_sim():
    spec = importlib.util.spec_from_file_location("cms_someip_sim", _SIM_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _exe(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


# ─── Launcher ──────────────────────────────────────────────────────────────────

def _launch(args: list[str], env: dict, settle_s: float = 0.0) -> int:
    """Run the launcher in its own process group, wait for the (fake) agent to exit, then stop the
    group: the simulator loop is a background job of the launcher and outlives the agent, as it
    would outlive nothing in a container (the container ends with its PID 1). Returns the PID."""
    proc = subprocess.Popen(["sh", str(_LAUNCHER), *args], env=env, start_new_session=True)
    try:
        proc.wait(timeout=20)
        time.sleep(settle_s)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    return proc.pid


class TestLauncher:
    def _env(self, tmp_path, **extra) -> dict:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "CMS_FWE_BIN": str(_exe(tmp_path / "fwe", 'echo "agent $*" >> "$OUT"\nsleep 2\n')),
            "CMS_SOMEIP_SIM_CMD": str(_exe(tmp_path / "sim", 'echo sim >> "$OUT"\n')),
            "CMS_SOMEIP_RESTART_S": "0",
            "OUT": str(tmp_path / "out.log"),
        }
        env.update(extra)
        return env

    def test_execs_the_agent_with_the_same_arguments(self, tmp_path):
        env = self._env(tmp_path, CMS_SOMEIP_SIM="false")
        _launch(["/etc/aws-iot-fleetwise/config-0.json"], env)
        assert (tmp_path / "out.log").read_text().splitlines() == ["agent /etc/aws-iot-fleetwise/config-0.json"]

    def test_agent_replaces_the_launcher_process(self, tmp_path):
        """exec: the agent keeps the launcher's PID, so ECS signals reach it."""
        env = self._env(tmp_path, CMS_SOMEIP_SIM="false",
                        CMS_FWE_BIN=str(_exe(tmp_path / "pid", 'echo "$$" >> "$OUT"\n')))
        pid = _launch([], env)
        assert (tmp_path / "out.log").read_text().strip() == str(pid)

    def test_starts_the_simulator_and_restarts_it(self, tmp_path):
        env = self._env(tmp_path)
        _launch(["cfg"], env)
        lines = (tmp_path / "out.log").read_text().splitlines()
        assert "agent cfg" in lines
        assert lines.count("sim") >= 2, f"simulator not restarted: {lines}"

    def test_simulator_starts_before_the_agent_exits(self, tmp_path):
        """The simulator is the routing host, so it must not wait for anything from the agent."""
        env = self._env(tmp_path, CMS_FWE_BIN=str(_exe(tmp_path / "fwe2", 'sleep 2\necho agent-done >> "$OUT"\n')))
        _launch([], env, settle_s=0.2)
        lines = (tmp_path / "out.log").read_text().splitlines()
        assert lines and lines[0] == "sim", f"simulator didn't start while the agent ran: {lines}"

    def test_disabled_simulator_never_starts(self, tmp_path):
        env = self._env(tmp_path, CMS_SOMEIP_SIM="false")
        _launch(["cfg"], env)
        assert "sim" not in (tmp_path / "out.log").read_text().splitlines()

    def test_defaults_point_at_the_image_paths(self):
        text = _LAUNCHER.read_text()
        assert '"${CMS_FWE_BIN:-/usr/libexec/aws-iot-fleetwise/aws-iot-fleetwise-edge}"' in text
        assert '"${CMS_SOMEIP_SIM_CMD:-python3 /usr/lib/cms-someip/cms_someip_sim.py}"' in text
        assert text.rstrip().endswith('exec "$FWE_BIN" "$@"')


# ─── Simulator script ──────────────────────────────────────────────────────────

class _FakeManager:
    def __init__(self):
        self.started = None
        self.sets: list[tuple[str, object]] = []
        self.stopped = False

    def start(self, domain, instance, connection):
        self.started = (domain, instance, connection)

    def set_value(self, name, value):
        self.sets.append((name, value))

    def stop(self):
        self.stopped = True


class TestSimulatorScript:
    def test_values_follow_the_documented_pattern(self):
        sim = _load_sim()
        p = "Vehicle.ExampleSomeipInterface."
        assert sim.values_at(0) == {p + "X": 0, p + "Temperature": 20, p + "A1.A2.A": 0,
                                    p + "A1.A2.B": False, p + "A1.A2.D": 0.0, p + "A1.S": "cms-0"}
        assert sim.values_at(13) == {p + "X": 300, p + "Temperature": 23, p + "A1.A2.A": 13,
                                     p + "A1.A2.B": True, p + "A1.A2.D": 6.5, p + "A1.S": "cms-13"}

    def test_types_match_the_example_interface(self):
        """someipigen's set_value casts to the attribute's C++ type; a wrong Python type throws."""
        v = _load_sim().values_at(7)
        types = {k.rsplit(".", 1)[1] if "A2" not in k else "A2." + k.rsplit(".", 1)[1]: type(x) for k, x in v.items()}
        assert types == {"X": int, "Temperature": int, "A2.A": int, "A2.B": bool, "A2.D": float, "S": str}

    def test_run_offers_the_example_instance_publishes_and_stops(self):
        sim = _load_sim()
        m = _FakeManager()
        assert sim.run(m, ticks=3, sleep=lambda _s: None) == 3
        assert m.started == ("local", "commonapi.ExampleSomeipInterface", "someipigen")
        assert len(m.sets) == 3 * len(sim.values_at(0)) and m.stopped

    def test_run_stops_the_manager_on_error(self):
        sim = _load_sim()
        m = _FakeManager()

        def boom(_s):
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            sim.run(m, sleep=boom)
        assert m.stopped


# ─── Configs ───────────────────────────────────────────────────────────────────

class TestConfigs:
    def test_vsomeip_config_is_local_only(self):
        """No unicast address or services: those put SOME/IP on the host network, which every car on a
        HOST-network host shares. Service discovery must be switched off explicitly: vsomeip enables it
        by default (VSOMEIP_SD_DEFAULT_ENABLED; review cycle 1). The routing host is the simulator: with
        SD off, local events reach the agent only when the provider is the routing host."""
        cfg = json.loads(_VSOMEIP.read_text())
        assert set(cfg) == {"logging", "routing", "service-discovery"}
        assert cfg["service-discovery"] == {"enable": "false"}
        assert cfg["routing"] == _load_sim().CONNECTION == "someipigen"

    def test_commonapi_binding_is_someip(self):
        ini = configparser.ConfigParser()
        ini.read(_COMMONAPI)
        assert ini["default"]["binding"] == "someip"


# ─── Pins script (offline, with a fake git) ───────────────────────────────────

_REVIEWED = {
    "https://github.com/COVESA/vsomeip.git 3.5.1": "0b83e24d16e1611958194e9b727136522f46556b\trefs/tags/3.5.1",
    "https://github.com/COVESA/capicxx-core-runtime.git 3.2.4": "0e1d97ef0264622194a42f20be1d6b4489b310b5\trefs/tags/3.2.4",
    "https://github.com/COVESA/capicxx-someip-runtime.git 3.2.4": "86dfd69802e673d00aed0062f41eddea4670b571\trefs/tags/3.2.4",
    "https://github.com/pybind/pybind11.git v2.10.0": "8d298f32f3bf5c1854adeadf7f1ec1c236dd5221\trefs/tags/v2.10.0",
    "https://github.com/pybind/pybind11.git refs/tags/v2.10.0^{}": "aa304c9c7d725ffb9d10af08a3b34cb372307020\trefs/tags/v2.10.0^{}",
}
_VERSIONS = """export VERSION_VSOMEIP="3.5.1"
export VERSION_COMMON_API="3.2.4"
export VERSION_COMMON_API_SOMEIP="3.2.4"
export VERSION_COMMON_API_GENERATOR="3.2.15"
export VERSION_PYBIND11="v2.10.0"
"""


class TestPinsScript:
    def _run(self, tmp_path, refs=None, versions=_VERSIONS):
        (tmp_path / "tools").mkdir(exist_ok=True)
        (tmp_path / "tools" / "install-deps-versions.sh").write_text(versions)
        table = tmp_path / "refs.json"
        table.write_text(json.dumps(refs if refs is not None else _REVIEWED))
        bindir = tmp_path / "bin"
        bindir.mkdir(exist_ok=True)
        _exe(bindir / "git", f'exec python3 -c \'import json,sys; t=json.load(open("{table}")); '
                             'k=" ".join(sys.argv[2:4]); print(t[k]) if k in t else None\' "$@"\n')
        env = {"PATH": f"{bindir}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
        return subprocess.run(["sh", str(_PINS)], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)

    def test_passes_on_the_reviewed_pins(self, tmp_path):
        r = self._run(tmp_path)
        assert r.returncode == 0, r.stderr
        assert "pins OK" in r.stdout

    def test_fails_on_a_changed_version(self, tmp_path):
        r = self._run(tmp_path, versions=_VERSIONS.replace('VSOMEIP="3.5.1"', 'VSOMEIP="3.5.2"'))
        assert r.returncode == 1 and "VERSION_VSOMEIP" in r.stderr

    def test_fails_on_a_moved_tag(self, tmp_path):
        refs = dict(_REVIEWED)
        k = "https://github.com/COVESA/capicxx-someip-runtime.git 3.2.4"
        refs[k] = refs[k].replace("86dfd698", "00000000")
        r = self._run(tmp_path, refs=refs)
        assert r.returncode == 1 and "capicxx-someip-runtime" in r.stderr

    def test_fails_when_a_branch_shares_the_tag_name(self, tmp_path):
        refs = dict(_REVIEWED)
        k = "https://github.com/COVESA/vsomeip.git 3.5.1"
        refs[k] = refs[k] + "\n1111111111111111111111111111111111111111\trefs/heads/3.5.1"
        r = self._run(tmp_path, refs=refs)
        assert r.returncode == 1 and "vsomeip" in r.stderr

    def test_fails_on_a_moved_pybind11_commit(self, tmp_path):
        refs = dict(_REVIEWED)
        k = "https://github.com/pybind/pybind11.git refs/tags/v2.10.0^{}"
        refs[k] = refs[k].replace("aa304c9c", "bb304c9c")
        r = self._run(tmp_path, refs=refs)
        assert r.returncode == 1 and "pybind11" in r.stderr

    def test_pins_match_docs_tech_md(self):
        # docs/tech.md is publish-excluded, so this check runs internally only. On the public mirror the
        # pins are still checked against the shipped script by test_passes_on_the_reviewed_pins.
        # Skip only on a mirror-shaped tree (.gitlab-ci.yml is also stripped); an internal rename of
        # tech.md must fail, not skip. Issue 2026-12-11-mirror-lint-tech-md.
        root = _SIM.parents[1]
        path = root / "docs" / "tech.md"
        if not path.is_file() and not (root / ".gitlab-ci.yml").is_file():
            pytest.skip("docs/tech.md is not published (public mirror)")
        tech = path.read_text()
        for line in _REVIEWED.values():
            assert line.split("\t")[0] in tech or line.startswith("8d298f32"), line
