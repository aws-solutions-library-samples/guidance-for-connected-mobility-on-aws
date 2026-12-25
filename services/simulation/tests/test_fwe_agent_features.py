"""The agent features CMS's campaign validators trust must be built into Dockerfile.fwe.

Spec: .kiro/specs/2026-12-02-fwe-agent-feature-flags/ (D5).

Stage 2a (spec 2026-12-02-fwe-campaign-expressiveness, D12) adds deployment/config/fwe_agent.yaml:
`features.<name>: true|false` says what this deployment's FWE agents support, and the campaign API
refuses options a feature set to false would need. A feature set to true that the image doesn't
have would let the API accept campaigns the car ignores or uploads differently. So every feature
the file sets to true must map to something in Dockerfile.fwe, and the mapping must cover every
feature the file names.

Until 2a lands the file on main, the file-reading cases skip; the mapping cases still run.

Spec 2026-12-02-fwe-edge-interfaces (D9) adds seven features (obd_pids, include_active_dtcs,
uds_dtc_fetch, condition_based_fetch, upload_on_request, someip_collection, someip_commands) and the
setting fetch.min_trigger_interval_ms, which states the minFetchTriggerIntervalMs THIS tree's agent image
carries, so it must equal it. Whether that image is live yet is what condition_based_fetch says (off
until the image is rolled out; decisions.md 2026-12-02 "Review cycle 1 fixes").

    python3 -m pytest services/simulation/tests/test_fwe_agent_features.py -v
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

_REPO = Path(__file__).resolve().parents[3]
_DOCKERFILE = _REPO / "services" / "simulation" / "Dockerfile.fwe"
_FEATURES_FILE = _REPO / "deployment" / "config" / "fwe_agent.yaml"

# 2a D12's feature names.
_TWO_A_FEATURES = {"custom_function_examples", "named_signal_interface", "store_and_forward"}
# Stage 4 D9's feature names.
_STAGE4_FEATURES = {"obd_pids", "include_active_dtcs", "uds_dtc_fetch", "condition_based_fetch",
                    "upload_on_request", "someip_collection", "someip_commands"}
# Spec 2026-12-23-fwe-python-custom-functions's feature name.
_P481_FEATURES = {"python_custom_functions"}
_ALL_FEATURES = _TWO_A_FEATURES | _STAGE4_FEATURES | _P481_FEATURES


def _instructions(text: str) -> list[str]:
    out, cur = [], []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            cur.append(line[:-1].strip())
            continue
        cur.append(line)
        out.append(" ".join(cur))
        cur = []
    return out


def _stages(text: str) -> tuple[list[str], list[str]]:
    ins = _instructions(text)
    froms = [i for i, x in enumerate(ins) if x.upper().startswith("FROM ")]
    assert len(froms) == 2, "expected a builder and a final stage"
    return ins[froms[0]:froms[1]], ins[froms[1]:]


def _run_flags(stage: list[str], script: str) -> set[str]:
    runs = [x for x in stage if x.startswith("RUN ") and script in x]
    assert len(runs) == 1, f"expected one RUN of {script}, found {len(runs)}"
    return set(re.findall(r"--with-[a-z0-9-]+", runs[0]))


def _has_custom_functions(text: str) -> bool:
    builder, _ = _stages(text)
    return "--with-custom-function-examples" in _run_flags(builder, "./tools/build-fwe-native.sh")


def _has_named_signal_interface(text: str) -> bool:
    _, final = _stages(text)
    return "ENV ENABLE_NAMED_SIGNAL_INTERFACE=true" in final


def _has_store_and_forward(text: str) -> bool:
    builder, _ = _stages(text)
    return ("--with-store-and-forward-support" in _run_flags(builder, "./tools/build-fwe-native.sh")
            and "--with-store-and-forward-support" in _run_flags(builder, "./tools/install-deps-native.sh")
            and any(x.startswith("RUN git apply") and "0005-no-iot-jobs-on-demand-upload.patch" in x
                    for x in builder))


def _has_obd_interface(text: str) -> bool:
    """Upstream configure-fwe.sh adds obdInterface whenever --can-bus0 is given (the task
    definition passes it); the image must carry that script unchanged."""
    _, final = _stages(text)
    return "COPY --from=builder /build/aws-iot-fleetwise-edge/tools/configure-fwe.sh /usr/bin/" in final


def _has_uds_dtc_fetch(text: str) -> bool:
    builder, _ = _stages(text)
    return "--with-uds-dtc-example" in _run_flags(builder, "./tools/build-fwe-native.sh")


def _has_someip(text: str) -> bool:
    builder, final = _stages(text)
    return ("--with-someip-support" in _run_flags(builder, "./tools/build-fwe-native.sh")
            and "--with-someip-support" in _run_flags(builder, "./tools/install-deps-native.sh")
            and any(x.startswith("RUN git apply") and "0007-no-device-shadow-over-someip.patch" in x
                    for x in builder)
            and any(x.startswith("ENV ") and "ENABLE_SOMEIP_INTERFACE=true" in x for x in final)
            and "COPY fwe_someip/cms-fwe-launcher.sh /usr/bin/aws-iot-fleetwise-edge" in final)


def _has_micropython(text: str) -> bool:
    builder, _ = _stages(text)
    return ("--with-micropython-support" in _run_flags(builder, "./tools/build-fwe-native.sh")
            and "--with-micropython-support" in _run_flags(builder, "./tools/install-deps-native.sh"))


# feature -> (what makes it true in this image, check)
FEATURE_REQUIREMENTS = {
    "custom_function_examples": ("build flag --with-custom-function-examples", _has_custom_functions),
    "named_signal_interface": ("final-stage ENV ENABLE_NAMED_SIGNAL_INTERFACE=true", _has_named_signal_interface),
    "store_and_forward": ("--with-store-and-forward-support on build and install-deps, patch 5 applied",
                          _has_store_and_forward),
    "obd_pids": ("upstream configure-fwe.sh in the image (adds obdInterface)", _has_obd_interface),
    "include_active_dtcs": ("upstream configure-fwe.sh in the image (adds obdInterface)", _has_obd_interface),
    "uds_dtc_fetch": ("build flag --with-uds-dtc-example (registers DTC_QUERY)", _has_uds_dtc_fetch),
    "condition_based_fetch": ("--with-uds-dtc-example and the image's minFetchTriggerIntervalMs setting",
                              lambda t: _has_uds_dtc_fetch(t) and image_min_fetch_interval_ms(t) is not None),
    "upload_on_request": ("store and forward (build, install-deps, patch 5)", _has_store_and_forward),
    "someip_collection": ("--with-someip-support on build and install-deps, patch 7, ENABLE_SOMEIP_INTERFACE, launcher",
                          _has_someip),
    "someip_commands": ("--with-someip-support on build and install-deps, patch 7, ENABLE_SOMEIP_INTERFACE, launcher",
                        _has_someip),
    "python_custom_functions": ("--with-micropython-support on build and install-deps", _has_micropython),
}


def image_min_fetch_interval_ms(text: str) -> int | None:
    """minFetchTriggerIntervalMs the final stage writes into static-config.json."""
    _, final = _stages(text)
    edits = [x for x in final if x.startswith("RUN jq ") and "minFetchTriggerIntervalMs = " in x]
    if len(edits) != 1:
        return None
    m = re.search(r"minFetchTriggerIntervalMs = (\d+)", edits[0])
    return int(m.group(1)) if m else None


def image_forward_rate(text: str) -> int | None:
    """forwardTokenRefillsPerSecond the final stage writes into static-config.json."""
    _, final = _stages(text)
    edits = [x for x in final if x.startswith("RUN jq ") and ".staticConfig.storeAndForward =" in x]
    if len(edits) != 1:
        return None
    obj = re.search(r"\.staticConfig\.storeAndForward = (\{[^}]*\})", edits[0])
    return json.loads(obj.group(1)).get("forwardTokenRefillsPerSecond") if obj else None


def unmet(cfg: dict, dockerfile_text: str) -> list[str]:
    """Problems with a fwe_agent.yaml document against a Dockerfile; empty means consistent."""
    problems = []
    features = (cfg or {}).get("features") or {}
    for name, on in sorted(features.items()):
        if name not in FEATURE_REQUIREMENTS:
            problems.append(f"{name}: not mapped to a Dockerfile.fwe requirement in this test")
        elif on is True and not FEATURE_REQUIREMENTS[name][1](dockerfile_text):
            problems.append(f"{name}: set true but Dockerfile.fwe lacks {FEATURE_REQUIREMENTS[name][0]}")
        elif not isinstance(on, bool):
            problems.append(f"{name}: value {on!r} is not a boolean")
    rate = ((cfg or {}).get("store_and_forward") or {}).get("forward_records_per_s")
    if rate is not None and rate != image_forward_rate(dockerfile_text):
        problems.append(f"store_and_forward.forward_records_per_s {rate} != image's "
                        f"forwardTokenRefillsPerSecond {image_forward_rate(dockerfile_text)}")
    interval = ((cfg or {}).get("fetch") or {}).get("min_trigger_interval_ms")
    if interval is not None and interval != image_min_fetch_interval_ms(dockerfile_text):
        problems.append(f"fetch.min_trigger_interval_ms {interval} != image's "
                        f"minFetchTriggerIntervalMs {image_min_fetch_interval_ms(dockerfile_text)}")
    return problems


@pytest.fixture(scope="module")
def dockerfile_text() -> str:
    return _DOCKERFILE.read_text()


class TestMapping:
    def test_mapping_covers_exactly_2a_stage4_and_p481_features(self):
        assert set(FEATURE_REQUIREMENTS) == _ALL_FEATURES

    @pytest.mark.parametrize("feature", sorted(_ALL_FEATURES))
    def test_this_image_has_every_feature(self, dockerfile_text, feature):
        what, check = FEATURE_REQUIREMENTS[feature]
        assert check(dockerfile_text), f"{feature}: Dockerfile.fwe lacks {what}"

    def test_image_forward_rate_is_2a_value(self, dockerfile_text):
        assert image_forward_rate(dockerfile_text) == 10

    def test_image_min_fetch_interval_is_stage4_value(self, dockerfile_text):
        assert image_min_fetch_interval_ms(dockerfile_text) == 5000


class TestChecker:
    """The checker itself, on synthetic inputs, so a file that never arrives still leaves the
    rule tested."""

    @pytest.fixture
    def all_true(self):
        return {"features": {f: True for f in _ALL_FEATURES}, "store_and_forward": {"forward_records_per_s": 10},
                "fetch": {"min_trigger_interval_ms": 5000}}

    def test_real_dockerfile_all_true_is_consistent(self, dockerfile_text, all_true):
        assert unmet(all_true, dockerfile_text) == []

    def test_unmapped_feature_is_reported(self, dockerfile_text):
        assert unmet({"features": {"someip": False}}, dockerfile_text) == [
            "someip: not mapped to a Dockerfile.fwe requirement in this test"]

    def test_rate_mismatch_is_reported(self, dockerfile_text):
        assert unmet({"store_and_forward": {"forward_records_per_s": 20}}, dockerfile_text)

    def test_fetch_interval_mismatch_is_reported(self, dockerfile_text):
        assert unmet({"fetch": {"min_trigger_interval_ms": 1000}}, dockerfile_text) == [
            "fetch.min_trigger_interval_ms 1000 != image's minFetchTriggerIntervalMs 5000"]

    @pytest.mark.parametrize("feature,old,new", [
        ("custom_function_examples", "--with-custom-function-examples --with-store-and-forward-support",
         "--with-store-and-forward-support"),
        ("named_signal_interface", "ENV ENABLE_NAMED_SIGNAL_INTERFACE=true\n", ""),
        ("store_and_forward", "&& ./tools/install-deps-native.sh --with-store-and-forward-support",
         "&& ./tools/install-deps-native.sh"),
        ("store_and_forward", "RUN git apply --verbose /tmp/0005-no-iot-jobs-on-demand-upload.patch", ""),
        ("someip_collection", "RUN git apply --verbose /tmp/0007-no-device-shadow-over-someip.patch", ""),
        ("someip_commands", "ENV ENABLE_SOMEIP_INTERFACE=true", "ENV ENABLE_SOMEIP_INTERFACE=false"),
        ("someip_collection", "COPY fwe_someip/cms-fwe-launcher.sh /usr/bin/aws-iot-fleetwise-edge\n", ""),
        ("uds_dtc_fetch", "--with-uds-dtc-example \\\n", "\\\n"),
        ("obd_pids", "COPY --from=builder /build/aws-iot-fleetwise-edge/tools/configure-fwe.sh /usr/bin/\n", ""),
        ("condition_based_fetch", "RUN jq '.staticConfig.internalParameters.minFetchTriggerIntervalMs = 5000'",
         "RUN jq '.staticConfig.internalParameters.unrelated = 5000'"),
        ("python_custom_functions", "--with-someip-support \\\n    --with-micropython-support\n", "--with-someip-support\n"),
        ("python_custom_functions", "--with-someip-support \\\n        --with-micropython-support\n",
         "--with-someip-support\n"),
    ])
    def test_a_missing_requirement_is_reported(self, dockerfile_text, all_true, feature, old, new):
        assert dockerfile_text.count(old) == 1
        broken = dockerfile_text.replace(old, new)
        assert [p for p in unmet(all_true, broken) if p.startswith(feature)]

    def test_false_features_need_nothing(self, dockerfile_text):
        broken = dockerfile_text.replace("--with-custom-function-examples --with-store", "--with-store")
        assert unmet({"features": {"custom_function_examples": False}}, broken) == []


class TestFeaturesFile:
    @pytest.fixture(scope="class")
    def cfg(self):
        if not _FEATURES_FILE.exists():
            pytest.skip("deployment/config/fwe_agent.yaml is stage 2a's file and is not on this branch yet")
        return yaml.safe_load(_FEATURES_FILE.read_text())

    def test_file_is_consistent_with_this_image(self, cfg, dockerfile_text):
        assert unmet(cfg, dockerfile_text) == []

    def test_file_names_only_mapped_features(self, cfg):
        assert set((cfg.get("features") or {})) <= set(FEATURE_REQUIREMENTS)
