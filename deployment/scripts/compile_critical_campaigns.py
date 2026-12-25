#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Compile critical-event rules into FWE car campaigns (spec 2026-12-10-critical-events-stage-2 § D6, task T6.2).

Offline and read-only: never calls AWS (T8.1 does the staging write). Prints a plan and, with ``--out-dir``, writes
the compiled rows after both validators pass. A car campaign only triggers collection; the cloud rule re-checks the uploaded samples and decides.

Inputs
------
* Rule rows: ``seed_critical_events.ROWS`` (imported lazily) or ``--rows <file.json>`` (a JSON list of rows).
  Only rows carrying ``car_form`` compile. ``car_form`` (row level) holds:

  - ``condition`` (required): the car condition in FWE's language. It may be looser than the cloud rule and may
    read only the rule's inputs.
  - ``minimumIntervalMs`` (optional): FWE starts each condition's interval when it loads the car's campaign list
    (agent start, any campaign or manifest change) and evaluates no trigger inside it (prompts 453, 460), so the
    interval is also a hold after every load. A P0 row and a geofence car row (vehicle_moved) have the base
    1000 ms floor, which is also the default, so a car re-triggers at most once a second (S14). A P0 row is capped
    at ``P0_MAX_TRIGGER_INTERVAL_MS`` (2000, ``P0_TRIGGER_INTERVAL_INVALID``; prompt 460), the geofence row at
    ``MOVED_MAX_TRIGGER_INTERVAL_MS`` (5000, ``MOVED_TRIGGER_INTERVAL_INVALID``). A NOTICE row has the floor
    ``max(1000, history_ms)`` (below), which is also its default, so it never re-triggers inside the window it
    just uploaded. A smaller value is refused (``TRIGGER_INTERVAL_TOO_SHORT``). A P0 interval shorter than the
    history means a condition that goes true, false and true again inside the history fires before its buffer has
    refilled (FWE sends each sample once per scheme), so that upload may be too short for the cloud re-check
    (T7.1) to confirm: the record's scalars still reach the live windows, and the unconfirmed-trigger history write
    is throttled at ``max(1000, history_ms)`` (``CriticalEventEngine.carTriggerMinIntervalMs``). A condition that
    stays true never re-triggers (rising edge). Overlapping car times are treated as duplicates by the re-check.
    A load while an upload is collecting drops that upload (FWE ``clear()``, ``CollectionInspectionEngine.cpp:482``)
    and marks every condition currently true (``:480``), so a condition still true doesn't fire again on the new
    list; the cloud feed path is unaffected (``docs/tech.md`` F8).
  - ``priority`` (optional, default 0).
  - ``postTriggerCollectionDuration`` (optional, default 0). FWE uploads a trigger only after post-trigger
    collection ends (decisions.md 2026-12-11 "T1.1(d)"), so a P0 row may set it only up to the cloud rule's longest
    window W (T7.1d, decision 166 Q2), else ``P0_POST_TRIGGER_OVER_WINDOW``; the buffer then also holds P.
  - ``sample_interval_ms`` (optional): ``{"<signal_id>": ms}`` overriding the catalog's ``cycle_ms`` for an input.

* Model manifests: each model's decoded signal set from ``deployment/config/fwe_model_manifests.yaml``, computed
  the way ``seed_meridian_decoder_manifests`` does (``_lib/decoder_rows.candidate_rows`` filtered by
  ``fwe_model_manifest_content.signal_set``) over the checked-in catalog seed.
* Signal catalog: ``deployment/scripts/signal_catalog_seed.json`` (signal IDs, ``cycle_ms``, ``data_type``, ``unit``).

Output rows
-----------
One row per (rule with ``car_form``, model whose manifest decodes every input). A model missing an input gets no row
and a ``SKIP`` line naming the missing IDs. Powertrain gate (spec D5, as the engine loads it): a row with
``powertrains`` (or ``requires_engine: true`` without it, meaning ``[ICE, HYBRID]``) compiles only onto models whose
manifest ``powertrain`` maps into the list (``EV``, ``ICE_GASOLINE``/``ICE_DIESEL`` → ``ICE``, ``HYBRID``); other
models get a ``SKIP`` line ("powertrain EV not in [ICE]"). Row fields follow ``data_processing_api.create_campaign``'s template
write (``campaignId``, ``campaignName``, ``status``, ``targetArn``, ``description``, ``collectionScheme``,
``signalsToCollect``, ``owner``, ``restrictToDecoderManifest``), except ``createdAt``, which the writer (T8.1) stamps
so this output stays byte-identical across runs. ``campaignName`` is ``cms-critical-<event>`` (``event_id`` without
``critical_event.``); ``campaignId`` is ``<campaignName>#<decoderManifestRef>``.

Sample buffer per input (``signalOptions[<id>]``)::

    history_ms     = cloud_ms + car_ms (+ postTriggerCollectionDuration in the buffer)
      cloud_ms     = max over the cloud rule's window terms (clear excluded) of 2*W for last_window_*(signal(x), W)
                     and 3*W for prev_last_window_*(signal(x), W); 0 if none
      car_ms       = max over the car condition's window terms of W (last_window_*) and 2*W (prev_last_window_*)
    interval_ms    = car_form.sample_interval_ms[id], else the catalog's cycle_ms for the input, except that a catalog
                     cycle_ms above half the input's DBC frame cycle and at most the frame cycle compiles as
                     frame_cycle // 2 (the half-cycle rule below)
    rate_ms        = max(interval_ms, the input's DBC frame cycle) for a sample_interval_ms override, else the
                     catalog's cycle_ms (a halved default still keeps one sample per frame, so its buffer is sized
                     as before)
    maxSampleCount = ceil(history_ms / rate_ms) + 1
    minimumSamplingIntervalMs = interval_ms

Why these terms (review g6a cycle 2 W2): the engine's windows are epoch-aligned (``WindowState``) and close only on
a later reading, so at a reading at time t the last closed window starts up to 2W before t (``prev_``: 3W). The
car's own windows are anchored on its clock, not the epoch, so a windowed car condition fires up to one car window
(``prev_``: two) after the cloud's windows could first match; the upload keeps that much more. The +1 is the sample
at the oldest window's open edge; a rule with no windows keeps the latest reading only. An input with no known
interval is refused (``SAMPLE_INTERVAL_UNKNOWN``); a count over the CMS cap is refused by the validator
(``SAMPLE_BUFFER_OVER_CAP``).

``car_form.sample_interval_ms[id]`` must be at least ``SAMPLE_INTERVAL_FLOOR_MS`` (10) and at most the catalog's
``cycle_ms`` (when the catalog has one), and the input must have a DBC frame cycle (``GenMsgCycleTime``) in
``compile_rows``' ``frame_cycles``, else ``SAMPLE_INTERVAL_INVALID``. It may be below the frame cycle: FWE v1.3.5
keeps a frame only when ``receiveTime >= lastSample + minimumSampleIntervalMs``, so an interval equal to the cycle
drops every frame that arrives early and halves the kept rate on a jittery bus (review g6a cycle 3 W1). The car
can't sample faster than the frame arrives, so the count is sized from ``rate_ms`` above. The CLI reads the frame
cycles from the DBC (``load_frame_cycles``).

Half-cycle rule (review t71 cycle 1 W2, the rule decision 152 W1 applied to TPMS at 500 ms): an input that keeps
every frame (interval at most its DBC frame cycle) must sample at most every ``frame_cycle // 2`` ms. With the
interval near the cycle, a frame arriving a few ms early is dropped, and a 2 s window can be left without a closing
sample (``tire_blowout``'s 1401 at 100 ms missed jittered blowouts). An explicit ``sample_interval_ms`` in
``(frame_cycle // 2, frame_cycle]`` is refused (``SAMPLE_INTERVAL_INVALID``); a catalog default in that range compiles
as ``frame_cycle // 2`` (so 1401, 66, 56, 60 and 1407 at a 100 ms frame compile at 50 ms). An interval above the frame
cycle decimates on purpose and is left alone. Inputs with no known frame cycle are not checked (the CLI always
passes the DBC's).

Refusals (exit 2, nothing written)
----------------------------------
* ``EVENT_RULE_NOT_CAR_EXPRESSIBLE``: ``rule_type`` other than ``condition`` (``hold``, ``sequence``, ``absence``
  are cloud-only, spec D3), or a car condition deeper than FWE's expression depth (``condition_grammar._MAX_DEPTH``,
  the limit ``campaign_validation`` enforces).
* ``EVENT_ID_INVALID``: ``event_id`` not ``critical_event.[a-z0-9_]+``.
* ``CAMPAIGN_NAME_INVALID``: the compiled ``campaignName`` fails ``campaign_names.create_name_error``'s ``@`` or
  128-unit length check (it is part of every sync ID).
* ``SEVERITY_UNKNOWN``: ``severity_hint`` missing or outside ``KNOWN_SEVERITY_HINTS`` (the values
  ``seed_critical_events.ROWS`` uses), so a typo can't skip the P0 checks.
* ``DUPLICATE_CAMPAIGN_ID``: two rows compile to the same ``campaignId``.
* ``TRIGGER_INTERVAL_TOO_SHORT``: ``car_form.minimumIntervalMs`` below the row's floor (1000 ms for a P0 or
  geofence row, ``max(1000, history_ms)`` for a NOTICE row).
* ``P0_TRIGGER_INTERVAL_INVALID``: a P0 ``car_form.minimumIntervalMs`` above ``P0_MAX_TRIGGER_INTERVAL_MS`` (2000).
* ``CAR_CONDITION_INVALID``, ``CAR_CONDITION_SIGNAL_NOT_INPUT`` (the car condition reads a signal not in the
  row's ``inputs[]`` or any form's), ``P0_POST_TRIGGER_OVER_WINDOW``, ``SAMPLE_INTERVAL_UNKNOWN``, ``CAR_FORM_INVALID``.
* ``UNIT_MISMATCH``: an input (row-level or any form's) whose ``unit`` differs from the catalog seed's, is missing,
  or names a signal not in the catalog, by ``seed_critical_events.check_units``'s rule (``unit_normalise``; a bool
  input needs unit ``"bool"`` and a [0, 1] range). ``car_form`` numbers are in the inputs' units, so a row left in
  mph or °F against a VSS-unit catalog is refused rather than compiled (VSS review p243 c1 W4).
* ``SAMPLE_BUFFER_OVER_TOTAL``: the row's summed ``maxSampleCount`` exceeds ``FULL_SAMPLE_TOTAL_CAP`` (4000), the
  most samples ``FWTelemetryProcessor`` keeps in a car-trigger record (decision 52).
* ``NO_MODEL_DECODES_INPUTS``: a ``car_form`` row that no model manifest can run (every model SKIPs it), so a
  run can't attach nothing and report success.
* ``POWERTRAIN_UNKNOWN``: a powertrain-gated row while some model's manifest ``powertrain`` is missing or unknown,
  so the row is never compiled onto a car the engine would skip it on; or a row whose ``powertrains`` names a value
  outside ``MANIFEST_POWERTRAINS``' values (``["ice"]``), named in the message.
* ``SAMPLE_INTERVAL_INVALID``: a ``car_form.sample_interval_ms`` below 10 ms, above the catalog's ``cycle_ms``, not
  a positive integer, for a signal that isn't an input, for an input with no known DBC frame cycle, or above half
  the input's frame cycle while at most the frame cycle (the half-cycle rule).
* Geofencing T7.2: a ``family: geofence`` row other than ``critical_event.vehicle_moved`` with ``car_form``:
  ``EVENT_RULE_NOT_CAR_EXPRESSIBLE`` (fence rules run only in the cloud). The ``vehicle_moved`` row has no cloud
  condition (the engine's VehicleMovedEvaluator decides on the uploaded samples); its severity class comes from
  ``severity`` (``high``/``info`` → NOTICE, else ``SEVERITY_UNKNOWN``); its ``postTriggerCollectionDuration`` must be
  an integer in [``MOVED_MIN_POST_TRIGGER_MS``, ``MOVED_MAX_POST_TRIGGER_MS``] (62 000-90 000), else
  ``MOVED_POST_TRIGGER_INVALID``; its interval floor is 1000 ms and its cap ``MOVED_MAX_TRIGGER_INTERVAL_MS`` (5000,
  else ``MOVED_TRIGGER_INTERVAL_INVALID``; prompt 453). Geofence rows stay out of the coverage
  plan.
* ``CLEAR_HOLD_TOO_SHORT``: a row-level or any form's ``clear.hold_ms`` below ``ENGINE_FRESHNESS_CUTOFF_MS``
  (60 000): a car trigger notifies on freshness alone, so the clear hold must outlast the cutoff (review t71 c2 S1).
* Any ``campaign_validation.validate_campaign_content`` error on any compiled row.
* With ``--out-dir`` (and no ``--no-java-check``): ``CampaignSchemeValidatorLiveRowsTest#noRunningRowOrTemplateIsRefused``
  (the method that validates the rows; ``JAVA_TEST``) failing for any model, or mvn not runnable.

Files (``--out-dir``)
---------------------
``--out-dir`` must be new or empty. Everything is written to a temp dir beside it, the Java check runs against
those files, and the temp dir is moved to ``--out-dir`` only after every validator passed; on any refusal the temp
dir is deleted and ``--out-dir`` stays absent or empty.

``campaigns.json`` is ``{"metadata": {"java_validated", "validators"[, "warning"]}, "campaigns": [rows]}``. With
``--no-java-check`` ``java_validated`` is false and ``warning`` is ``"not Java-validated"`` (also printed); T8.1
must not write such output to staging. Per model, ``java/<ref>/`` holding ``rows.json`` (DynamoDB
wire format, as ``fwe_sync_preflight`` writes), ``manifest_ids.txt`` (first token the manifest name, then that
model's decoded IDs), ``string_ids.txt`` and ``features.json`` for ``CampaignSchemeValidatorLiveRowsTest``. The mvn
command per model (with its final ``--out-dir`` paths) is printed and run (``mvn -o``, in ``modules/flink``, with
``-DskipTests=false -Dmaven.test.skip=false`` so a skip flag in the operator's ``MAVEN_OPTS`` can't turn the check
into a no-op) unless ``--no-java-check``. Without ``--out-dir`` only ``campaign_validation`` runs and the plan says "not Java-validated". The first token of ``manifest_ids.txt`` is the manifest name,
not a published sync ID: the rows are templates, so the test's RUNNING-row drift check has nothing to compare.

Exit codes: 0 compiled (or nothing to compile), 2 refusal, validation error, Java check failure or a non-empty
``--out-dir``.

Usage::

    python3 deployment/scripts/compile_critical_campaigns.py [--rows rows.json] [--out-dir DIR [--no-java-check]]
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", ".."))
_LAMBDA_DIR = os.path.join(_REPO_ROOT, "services", "data_processing", "lambda")
for _p in (_LAMBDA_DIR, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import campaign_validation  # noqa: E402
from campaign_names import _CRITICAL_REFUSAL, create_name_error  # noqa: E402
from condition_grammar import ConditionError, parse_condition_tree  # noqa: E402
from condition_grammar import _MAX_DEPTH as FWE_MAX_EXPRESSION_DEPTH  # noqa: E402  (campaign_validation's limit)
# The seeder's unit rule (Java UnitNotation + EventRuleValidator BOOL_UNIT), reused so there is one copy. Imports
# boto3, makes no call; bound here so a test that swaps sys.modules["seed_critical_events"] for ROWS keeps it.
from seed_critical_events import check_units as _seed_check_units  # noqa: E402

CATALOG_SEED_PATH = os.path.join(_HERE, "signal_catalog_seed.json")
FLINK_DIR = os.path.join(_REPO_ROOT, "modules", "flink")

NAME_PREFIX = "cms-critical-"
EVENT_ID_PREFIX = "critical_event."
CAR_EXPRESSIBLE_RULE_TYPES = frozenset({"condition"})
NOT_CAR_EXPRESSIBLE = "EVENT_RULE_NOT_CAR_EXPRESSIBLE"
NO_MODEL_DECODES_INPUTS = "NO_MODEL_DECODES_INPUTS"
NOT_JAVA_VALIDATED = "not Java-validated"
UNIT_MISMATCH = "UNIT_MISMATCH"
SAMPLE_BUFFER_OVER_TOTAL = "SAMPLE_BUFFER_OVER_TOTAL"
# FWTelemetryProcessor.FULL_SAMPLE_TOTAL_CAP: the most samples a cms-critical-* record carries across all its
# fields. A campaign whose summed maxSampleCount exceeds it would have its oldest samples cut by the processor, so
# the cloud re-check couldn't see its windows: refused here instead (decision 52). Pinned to the Java constant by
# test_total_sample_cap_matches_the_java_processor.
FULL_SAMPLE_TOTAL_CAP = 4000
_CAR_FORM_KEYS = frozenset({
    "condition", "minimumIntervalMs", "postTriggerCollectionDuration", "priority", "sample_interval_ms",
})
# S14 / security review g6 T6.2/T6.3 W2: the trigger interval floor. A compiled campaign may fire at most once per
# MIN_TRIGGER_INTERVAL_MS, so honest cars can't flood the pipeline with back-to-back records; a NOTICE row's floor
# is max(MIN_TRIGGER_INTERVAL_MS, history_ms).
MIN_TRIGGER_INTERVAL_MS = 1000
TRIGGER_INTERVAL_TOO_SHORT = "TRIGGER_INTERVAL_TOO_SHORT"
# The engine records, but doesn't notify, a match whose completing sample is older than this
# (CriticalEventEngine.FRESHNESS_CUTOFF_MS, pinned by test); the clear-hold check below uses it.
ENGINE_FRESHNESS_CUTOFF_MS = 60_000
# Prompt 460 (v0.6.1 S3; geofencing decision 166): FWE sets each condition's last-trigger time to the moment it
# loads the car's campaign list (CollectionInspectionEngine.cpp:278-279, v1.3.5) and marks nothing for upload
# before last trigger + minimumIntervalMs (:727-729). Agents start with the ignition (and the sim's with every
# drive), so a history-sized P0 interval (tire 9 s, stall 9 s, vibration 30 s) held a P0 event in a drive's first
# seconds for that long. P0 rows now have the base 1000 ms floor and default, and anything above 2000 is refused:
# the post-load hold stays at most 2 s. The rate stays bounded: at most one trigger a second, none while an upload
# is still collecting (:731-736, :984-995; postTriggerCollectionDuration), none until a rising-edge condition has
# evaluated false. This cap also replaces review g6 cycle 4 W1's 45 s freshness cap (60 s cutoff minus a 15 s
# upload margin): a P0 trigger held inside the interval is held at most 2 s. Pinned by
# test_p0_interval_floor_default_and_cap.
P0_MAX_TRIGGER_INTERVAL_MS = 2_000
P0_TRIGGER_INTERVAL_INVALID = "P0_TRIGGER_INTERVAL_INVALID"
# T7.1d (decision 166 Q2, reverses T1.1(d)'s blanket 0): a P0 row may declare postTriggerCollectionDuration P up to
# its longest cloud window W. FWE uploads at trigger + P, so P adds that much to every car-triggered alert; with a
# car window of W and P = W the upload carries the epoch-aligned cloud window the car's own window straddled
# (tests/test_car_trigger_confirmable.py). A row with no cloud window (crash_stopped) is bound to 0.
P0_POST_TRIGGER_OVER_WINDOW = "P0_POST_TRIGGER_OVER_WINDOW"
# The severity_hint values seed_critical_events.ROWS uses (pinned by test_known_severities_are_the_seeds). Anything
# else is refused, so "p0" or a typo can't skip the P0 checks.
KNOWN_SEVERITY_HINTS = frozenset({"P0", "NOTICE"})
# Powertrain gate (spec D5): a manifest's ``powertrain`` as the engine's PowertrainLookup maps it (ICE_GASOLINE /
# ICE_DIESEL → ICE). Any other value, or none, is unknown: a gated row refuses rather than compile onto that model.
MANIFEST_POWERTRAINS = {"EV": "EV", "ICE_GASOLINE": "ICE", "ICE_DIESEL": "ICE", "HYBRID": "HYBRID"}
# EventRule.ENGINE_POWERTRAINS: what ``requires_engine: true`` on a row without ``powertrains`` loads as.
ENGINE_POWERTRAINS = ("ICE", "HYBRID")
POWERTRAIN_UNKNOWN = "POWERTRAIN_UNKNOWN"
# Geofencing T7.2 (spec 2026-12-12-geofencing D7): ``family: geofence`` rows are fence rules the engine evaluates
# against fences, never car-expressible, except the one named here, whose car trigger makes a parked FWE car upload
# when it starts moving with the ignition off. The engine's VehicleMovedEvaluator (moving_ignition_off: a 60 s
# hold) decides on the uploaded samples, so the row carries no cloud condition: its buffer is the post-trigger
# collection alone, which must cover the hold (MOVED_MIN_POST_TRIGGER_MS) and stay within the engine's per-input
# sample bound (MOVED_MAX_POST_TRIGGER_MS). Pinned to VehicleMovedEvaluator's constants by test.
GEOFENCE_FAMILY = "geofence"
GEOFENCE_CAR_TRIGGER_EVENTS = frozenset({"critical_event.vehicle_moved"})
# A geofence row's ``severity`` (D8: p0 | high | info) as the compiler's severity class. Only high and info rows are
# car-expressible; anything else (a p0 geofence row, a typo, no severity) is SEVERITY_UNKNOWN.
GEOFENCE_SEVERITY_CLASS = {"high": "NOTICE", "info": "NOTICE"}
MOVED_HOLD_MS = 60_000
MOVED_POST_TRIGGER_MARGIN_MS = 2_000
MOVED_MIN_POST_TRIGGER_MS = MOVED_HOLD_MS + MOVED_POST_TRIGGER_MARGIN_MS
MOVED_MAX_POST_TRIGGER_MS = 90_000
MOVED_POST_TRIGGER_INVALID = "MOVED_POST_TRIGGER_INVALID"
# Prompt 453 (T7.6 runs 1-3): FWE starts each condition's minimumIntervalMs when it loads the car's campaign list
# ("Overwrite last trigger time 0 with current time", CollectionInspectionEngine.cpp:279, v1.3.5), i.e. at every
# agent start and every campaign or manifest change, and evaluates no trigger inside it. A tow that starts within
# the interval of that load is held until the interval ends; with 90 s the upload came after the 15 s feed had
# opened the episode (and after the live check stopped). The cap is a judgment bound, not an ordering guarantee:
# the car upload lands at trigger + 62 s + latency and the feed at onset + 60-75 s, so the two race at any interval;
# 5 s keeps the post-load hold small next to the 62 s collection. The floor is the base MIN_TRIGGER_INTERVAL_MS:
# FWE never re-triggers a condition whose upload is still collecting (mConditionsTriggeredWaitingPublished,
# CollectionInspectionEngine.cpp:731-733), so the post-trigger collection alone keeps one upload per 62 s.
# A second load effect no interval fixes: clear() (:480) marks every condition "currently true", so a rising-edge
# trigger can stay silent if the load comes after the tow began (p453 run 1 loaded 4 s after the onset). Pinned by
# test_moved_interval_bounds.
MOVED_MAX_TRIGGER_INTERVAL_MS = 5_000
MOVED_TRIGGER_INTERVAL_INVALID = "MOVED_TRIGGER_INTERVAL_INVALID"
# The one CampaignSchemeValidatorLiveRowsTest method that validates the compiled rows. The class's other live test
# (noSyncIdDrift) needs LIVE_CAR_MANIFESTS_FILE and plans published cars, which template rows don't have.
JAVA_TEST = "CampaignSchemeValidatorLiveRowsTest#noRunningRowOrTemplateIsRefused"
_EVENT_ID_RE = re.compile(r"critical_event\.[a-z0-9_]+")
_DEFAULT_PRIORITY = 0
_OWNER = "oem"

_WINDOW_RE = re.compile(
    r"(prev_)?last_window_(?:min|max|avg)\(\s*signal\(\s*\d+\s*\)\s*,\s*(\d+)\s*\)"
)


class Refusal(Exception):
    """A rule row that can't become a car campaign."""

    def __init__(self, event_id: str, code: str, message: str) -> None:
        super().__init__(f"{event_id} {code}: {message}")
        self.event_id = event_id
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

def load_rule_rows(path: str | None = None) -> list:
    """Rule rows from *path* (JSON list) or, lazily, ``seed_critical_events.ROWS``."""
    if path:
        with open(path, encoding="utf-8") as fh:
            rows = json.load(fh)
        if not isinstance(rows, list):
            raise ValueError(f"{path}: expected a JSON list of rule rows")
        return rows
    import seed_critical_events  # noqa: PLC0415  (lazy: imports boto3, makes no call)

    return list(seed_critical_events.ROWS)


def load_catalog(path: str = CATALOG_SEED_PATH) -> list:
    """The signal catalog seed rows."""
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def catalog_index(catalog: list) -> dict:
    """``{signal_id: {"cycle_ms": int|None, "string": bool, "unit": str|None}}`` for catalog rows with a signal ID."""
    out: dict = {}
    for item in catalog:
        if "signal_id" not in item:
            continue
        cycle = item.get("cycle_ms")
        unit = item.get("unit")
        out[int(item["signal_id"])] = {
            "cycle_ms": int(cycle) if cycle not in (None, "") else None,
            "string": str(item.get("data_type", "")).lower() == "string",
            "unit": str(unit) if unit is not None else None,
        }
    return out


def load_model_signals(catalog: list, config_path: str | None = None) -> dict:
    """``{model: {"ref": decoderManifestRef, "signal_ids": frozenset}}`` from the checked-in definitions."""
    import fwe_model_manifest_content as content  # noqa: PLC0415
    from _lib import decoder_rows  # noqa: PLC0415

    config = content.load_config(config_path)
    rows = decoder_rows.candidate_rows(decoder_rows.catalog_ids(catalog))
    out: dict = {}
    for model in sorted(config.get("models", {})):
        kept, _drops = content.signal_set(model, catalog, rows, config)
        out[model] = {
            "ref": config["models"][model]["decoderManifestRef"],
            "signal_ids": frozenset(int(r["signalId"]) for r in kept if r.get("signalId") is not None),
            "powertrain": MANIFEST_POWERTRAINS.get(config["models"][model].get("powertrain")),
        }
    return out


# ---------------------------------------------------------------------------
# Compile
# ---------------------------------------------------------------------------

def _rule_inputs(row: dict) -> list:
    """Sorted unique input signal IDs of the row (its ``inputs``, or every form's)."""
    ids = {int(i["signal_id"]) for i in row.get("inputs") or []}
    for form in row.get("forms") or []:
        ids |= {int(i["signal_id"]) for i in form.get("inputs") or []}
    return sorted(ids)


def _check_units(row: dict, catalog_idx: dict) -> None:
    """Refuse (``UNIT_MISMATCH``) a row whose any input (row-level or any form's) has a unit other than the
    catalog's, no unit, or a signal not in the catalog, with ``seed_critical_events.check_units``'s rule (a bool
    input needs unit ``"bool"`` and a [0, 1] range). VSS review p243 c1 W4: a ``car_form`` left in mph would
    otherwise compile old-unit numbers onto VSS-unit cars."""
    event_id = str(row["event_id"])
    inputs = list(row.get("inputs") or [])
    for form in row.get("forms") or []:
        inputs.extend(form.get("inputs") or [])
    units = {sid: v["unit"] for sid, v in catalog_idx.items() if v.get("unit") is not None}
    errors = _seed_check_units([{"event_id": event_id, "inputs": inputs}], units)
    if errors:
        raise Refusal(event_id, UNIT_MISMATCH, "; ".join(errors))

def _cloud_conditions(row: dict) -> list:
    """The cloud rule's match conditions (``clear`` excluded)."""
    out: list = []

    def take(node: dict) -> None:
        if isinstance(node.get("condition"), str):
            out.append(node["condition"])
        for alt in node.get("any_of") or []:
            if isinstance(alt, dict) and isinstance(alt.get("condition"), str):
                out.append(alt["condition"])

    take(row)
    for form in row.get("forms") or []:
        if isinstance(form, dict):
            take(form)
    return out


def _rule_conditions(row: dict) -> list:
    """The cloud rule's match conditions (``clear`` excluded) plus the car condition (last)."""
    return _cloud_conditions(row) + [row["car_form"]["condition"]]


def _window_span(conditions: list, last_factor: int, prev_factor: int) -> int:
    longest = 0
    for expr in conditions:
        for prev, period in _WINDOW_RE.findall(expr):
            longest = max(longest, int(period) * (prev_factor if prev else last_factor))
    return longest


def history_ms(conditions: list) -> int:
    """Pre-trigger history the cloud windows in *conditions* need on the engine's epoch-aligned windows: 2W for
    ``last_window_*``, 3W for ``prev_last_window_*`` (module docstring); 0 if none."""
    return _window_span(conditions, 2, 3)


def car_lag_ms(car_condition: str) -> int:
    """How long after the cloud's windows could first match a windowed car condition may fire: its longest window
    (W, ``prev_``: 2W); 0 for an instantaneous car condition."""
    return _window_span([car_condition], 1, 2)


def row_history_ms(row: dict) -> int:
    """``history_ms`` of the cloud rule plus ``car_lag_ms`` of the car condition (module docstring)."""
    return history_ms(_cloud_conditions(row)) + car_lag_ms(row["car_form"]["condition"])


def longest_cloud_window_ms(row: dict) -> int:
    """The longest window W of the cloud rule's match conditions (``prev_`` counts W too); 0 if none. A P0 row's
    ``postTriggerCollectionDuration`` bound (T7.1d)."""
    return _window_span(_cloud_conditions(row), 1, 1)


def buffer_ms(row: dict) -> int:
    """What a compiled buffer must hold: ``row_history_ms`` plus the samples kept after the trigger
    (``postTriggerCollectionDuration``), since FWE uploads the last ``maxSampleCount`` at trigger + P."""
    post = row["car_form"].get("postTriggerCollectionDuration", 0)
    return row_history_ms(row) + (post if isinstance(post, int) and not isinstance(post, bool) and post > 0 else 0)


def max_sample_count(hist_ms: int, interval_ms: int) -> int:
    """``ceil(history_ms / interval_ms) + 1`` (module docstring)."""
    return math.ceil(hist_ms / interval_ms) + 1


def event_name(event_id: str) -> str:
    """``cms-critical-<event>`` for ``critical_event.<event>``."""
    short = event_id[len(EVENT_ID_PREFIX):] if event_id.startswith(EVENT_ID_PREFIX) else event_id
    return NAME_PREFIX + short


def row_min_interval_floor(row: dict) -> int:
    """``min_interval_floor`` for *row*. A geofence car row (T7.2) has no history, so its floor is
    ``MIN_TRIGGER_INTERVAL_MS``: FWE itself doesn't re-trigger inside the upload it is collecting, and a longer interval
    holds a tow that starts soon after FWE loads its campaigns (``MOVED_MAX_TRIGGER_INTERVAL_MS``, prompt 453)."""
    if is_geofence_row(row):
        return MIN_TRIGGER_INTERVAL_MS
    return min_interval_floor(row_history_ms(row), row_severity(row))


def min_interval_floor(hist_ms: int, severity: str | None = None) -> int:
    """The smallest ``minimumIntervalMs`` a compiled campaign may carry, and its default.

    ``MIN_TRIGGER_INTERVAL_MS`` for a P0 row, whatever its history (prompt 460: the interval is also FWE's hold after
    every campaign load, ``P0_MAX_TRIGGER_INTERVAL_MS``); ``max(1000, history_ms)`` otherwise."""
    if severity == "P0":
        return MIN_TRIGGER_INTERVAL_MS
    return max(MIN_TRIGGER_INTERVAL_MS, hist_ms)


def is_geofence_row(row: dict) -> bool:
    """A ``family: geofence`` row (spec 2026-12-12-geofencing D8)."""
    return row.get("family") == GEOFENCE_FAMILY


def row_severity(row: dict):
    """The row's severity class: ``severity_hint`` for a critical-event row; for a geofence row its ``severity``
    through ``GEOFENCE_SEVERITY_CLASS`` (None when unmapped), never its ``severity_hint``."""
    if is_geofence_row(row):
        sev = row.get("severity")
        return GEOFENCE_SEVERITY_CLASS.get(sev) if isinstance(sev, str) else None
    return row.get("severity_hint")


def _check_row(row: dict) -> tuple:
    """Refuse a row that can't run on a car. Returns (inputs, car_form)."""
    raw_id = row.get("event_id")
    event_id = str(raw_id if raw_id is not None else "?")
    if not isinstance(raw_id, str) or not _EVENT_ID_RE.fullmatch(raw_id):
        raise Refusal(event_id, "EVENT_ID_INVALID", f"event_id {raw_id!r} must match critical_event.[a-z0-9_]+")
    name_error = create_name_error(event_name(raw_id), False)
    if name_error != _CRITICAL_REFUSAL:  # a cms-critical-* name that passes the '@' and length checks
        raise Refusal(event_id, "CAMPAIGN_NAME_INVALID", f"{event_name(raw_id)!r}: {name_error}")
    geofence = is_geofence_row(row)
    if geofence and raw_id not in GEOFENCE_CAR_TRIGGER_EVENTS:
        raise Refusal(event_id, NOT_CAR_EXPRESSIBLE,
                      "a fence rule runs only in the cloud (only "
                      f"{sorted(GEOFENCE_CAR_TRIGGER_EVENTS)} of the geofence family has a car trigger)")
    severity = row_severity(row)
    if not isinstance(severity, str) or severity not in KNOWN_SEVERITY_HINTS:
        field = "severity" if geofence else "severity_hint"
        raise Refusal(event_id, "SEVERITY_UNKNOWN",
                      f"{field} {row.get(field)!r} is not one of "
                      f"{sorted(GEOFENCE_SEVERITY_CLASS) if geofence else sorted(KNOWN_SEVERITY_HINTS)}")
    rule_type = row.get("rule_type", "condition")
    if rule_type not in CAR_EXPRESSIBLE_RULE_TYPES:
        raise Refusal(event_id, NOT_CAR_EXPRESSIBLE, f"rule_type {rule_type!r} runs only in the cloud")
    car = row["car_form"]
    if not isinstance(car, dict) or not isinstance(car.get("condition"), str) or not car["condition"].strip():
        raise Refusal(event_id, "CAR_FORM_INVALID", "car_form must be an object with a non-empty condition")
    unknown = sorted(set(car) - _CAR_FORM_KEYS)
    if unknown:
        raise Refusal(event_id, "CAR_FORM_INVALID", f"car_form has unknown keys {unknown}")
    inputs = _rule_inputs(row)
    if not inputs:
        raise Refusal(event_id, "CAR_FORM_INVALID", "the rule has no inputs")
    try:
        _tree, depth, cond_ids, _wins = parse_condition_tree(
            car["condition"], manifest_signal_ids=frozenset(), string_signal_ids=frozenset())
    except ConditionError as exc:
        if exc.code == "CONDITION_DEPTH":
            raise Refusal(event_id, NOT_CAR_EXPRESSIBLE,
                          f"car condition deeper than FWE's {FWE_MAX_EXPRESSION_DEPTH} levels") from None
        raise Refusal(event_id, "CAR_CONDITION_INVALID", f"{exc.code}: {exc}") from None
    if depth > FWE_MAX_EXPRESSION_DEPTH:
        raise Refusal(event_id, NOT_CAR_EXPRESSIBLE,
                      f"car condition depth {depth} exceeds FWE's {FWE_MAX_EXPRESSION_DEPTH} levels")
    stray = sorted(set(cond_ids) - set(inputs))
    if stray:
        raise Refusal(event_id, "CAR_CONDITION_SIGNAL_NOT_INPUT", f"car condition reads non-inputs {stray}")
    post = car.get("postTriggerCollectionDuration", 0)
    if geofence:
        # T7.2: the upload alone must hold the moved evaluator's 60 s hold (plus a margin), and stay within the
        # engine's per-input bound; VehicleMovedEvaluator.CAR_TRIGGER_{MIN,MAX}_POST_MS refuse the same range.
        if (not isinstance(post, int) or isinstance(post, bool)
                or not MOVED_MIN_POST_TRIGGER_MS <= post <= MOVED_MAX_POST_TRIGGER_MS):
            raise Refusal(event_id, MOVED_POST_TRIGGER_INVALID,
                          f"postTriggerCollectionDuration {post!r}: the vehicle_moved car trigger needs "
                          f"{MOVED_MIN_POST_TRIGGER_MS}-{MOVED_MAX_POST_TRIGGER_MS} ms, so one upload holds the "
                          f"engine's {MOVED_HOLD_MS} ms hold and the engine's sample bound keeps every sample")
    elif severity == "P0":
        bound = longest_cloud_window_ms(row)
        if not isinstance(post, int) or isinstance(post, bool) or not 0 <= post <= bound:
            raise Refusal(event_id, P0_POST_TRIGGER_OVER_WINDOW,
                          f"postTriggerCollectionDuration {post!r}: a P0 car campaign may wait at most the rule's "
                          f"longest cloud window ({bound} ms) after the trigger, since FWE uploads only at "
                          "trigger + postTriggerCollectionDuration (decisions T1.1(d), T7.1d)")
    _check_clear_holds(event_id, row)
    return inputs, car


CLEAR_HOLD_TOO_SHORT = "CLEAR_HOLD_TOO_SHORT"


def _check_clear_holds(event_id: str, row: dict) -> None:
    """Refuse a ``car_form`` row whose row-level or any form's ``clear.hold_ms`` is below
    ``ENGINE_FRESHNESS_CUTOFF_MS`` (review t71 c2 S1). The engine notifies a car trigger on the completing sample's
    freshness alone, not the record's in-order flag, so a fresh trigger whose car time is older than a cloud clear can
    open a second, notified episode. A hold at least the cutoff means the car condition was TRUE during the clear's
    hold (a real recurrence). A missing or non-numeric ``hold_ms`` is the seeder's refusal (``EventRuleValidator``)."""
    clears = [("row", row.get("clear"))]
    for form in row.get("forms") or []:
        if isinstance(form, dict):
            clears.append((f"form {form.get('name')!r}", form.get("clear")))
    for where, clear in clears:
        hold = clear.get("hold_ms") if isinstance(clear, dict) else None
        if isinstance(hold, (int, float)) and not isinstance(hold, bool) and hold < ENGINE_FRESHNESS_CUTOFF_MS:
            raise Refusal(event_id, CLEAR_HOLD_TOO_SHORT,
                          f"{where} clear.hold_ms {hold} is below the engine's {ENGINE_FRESHNESS_CUTOFF_MS} ms "
                          "freshness cutoff: a fresh car trigger older than the clear could open a second, "
                          "notified episode")


SAMPLE_INTERVAL_INVALID = "SAMPLE_INTERVAL_INVALID"
SAMPLE_INTERVAL_FLOOR_MS = 10


def _sample_intervals(row: dict, car: dict, inputs: list, catalog_idx: dict, frame_cycles: dict) -> dict:
    """``car_form.sample_interval_ms`` as ``{signal_id: ms}``, refused (``SAMPLE_INTERVAL_INVALID``) unless each
    value is an integer for an input with a known DBC frame cycle (in *frame_cycles*), at least
    ``SAMPLE_INTERVAL_FLOOR_MS`` and at most the catalog's ``cycle_ms`` (when the catalog has one). A value below the
    frame cycle is allowed: FWE keeps a frame only when it arrives at least the interval after the last kept one, so
    an interval equal to the cycle drops every frame that arrives early (review g6a cycle 3 W1)."""
    event_id = str(row["event_id"])
    raw = car.get("sample_interval_ms") or {}
    if not isinstance(raw, dict):
        raise Refusal(event_id, SAMPLE_INTERVAL_INVALID, "car_form.sample_interval_ms must be an object")
    out: dict = {}
    for key, value in raw.items():
        try:
            sid = int(key)
        except (TypeError, ValueError):
            raise Refusal(event_id, SAMPLE_INTERVAL_INVALID, f"signal {key!r} is not a signal ID") from None
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise Refusal(event_id, SAMPLE_INTERVAL_INVALID,
                          f"signal {sid}: {value!r} must be a positive integer (ms)")
        if sid not in inputs:
            raise Refusal(event_id, SAMPLE_INTERVAL_INVALID, f"signal {sid} is not an input of the row")
        if sid not in frame_cycles:
            raise Refusal(event_id, SAMPLE_INTERVAL_INVALID,
                          f"signal {sid}: no DBC frame cycle known (pass frame_cycles), so the effective sampling "
                          "rate and its buffer can't be sized")
        if value < SAMPLE_INTERVAL_FLOOR_MS:
            raise Refusal(event_id, SAMPLE_INTERVAL_INVALID,
                          f"signal {sid}: {value} ms is below the {SAMPLE_INTERVAL_FLOOR_MS} ms floor")
        cycle = (catalog_idx.get(sid) or {}).get("cycle_ms")
        if cycle is not None and value > cycle:
            raise Refusal(event_id, SAMPLE_INTERVAL_INVALID,
                          f"signal {sid}: {value} ms is above the catalog cycle_ms {cycle} ms")
        frame = frame_cycles[sid]
        if frame // 2 < value <= frame:
            raise Refusal(event_id, SAMPLE_INTERVAL_INVALID,
                          f"signal {sid}: {value} ms is above half its {frame} ms DBC frame cycle: FWE drops a frame "
                          f"that arrives early, so sample at most every {frame // 2} ms (review t71 c1 W2)")
        out[sid] = value
    return out


def default_sample_interval(cycle_ms: int, frame_ms: int | None) -> int:
    """The compiled interval for an input without a ``sample_interval_ms``: the catalog's *cycle_ms*, halved to
    ``frame_ms // 2`` when it lies in ``(frame_ms // 2, frame_ms]`` (the half-cycle rule); unchanged with no frame
    cycle or a decimating cycle above the frame's."""
    if frame_ms and frame_ms // 2 < cycle_ms <= frame_ms:
        return frame_ms // 2
    return cycle_ms


def load_frame_cycles(catalog: list, dbc_path: str | None = None) -> dict:
    """``{signal_id: GenMsgCycleTime ms}`` for every DBC signal with a catalog ID and a frame cycle."""
    import cantools  # noqa: PLC0415  (deployment venv)
    from _lib import decoder_rows  # noqa: PLC0415

    ids = decoder_rows.catalog_ids(catalog)
    fqns = decoder_rows.dbc_signal_fqn()
    db = cantools.database.load_file(dbc_path or decoder_rows.DBC_PATH)
    out: dict = {}
    for msg in db.messages:
        if not msg.cycle_time:
            continue
        for sig in msg.signals:
            sid = ids.get(fqns.get(sig.name, ""))
            if sid is not None:
                out[int(sid)] = int(msg.cycle_time)
    return out


def row_powertrains(row: dict) -> tuple | None:
    """The powertrains a row runs on, as the engine loads them: ``powertrains`` when non-empty, else
    ``ENGINE_POWERTRAINS`` for ``requires_engine: true``, else None (every powertrain)."""
    powertrains = row.get("powertrains") or []
    if powertrains:
        return tuple(str(p) for p in powertrains)
    if row.get("requires_engine") is True:
        return ENGINE_POWERTRAINS
    return None


def compile_rows(rows: list, models: dict, catalog_idx: dict, frame_cycles: dict | None = None) -> tuple:
    """Compile *rows* for *models*.

    Returns ``(campaigns, skips, refusals)``: campaigns sorted by ``campaignId``; skips as
    ``(campaignName, model, missing_ids)`` for a model missing inputs or ``(campaignName, model, reason)`` (a str)
    for a model whose powertrain the row excludes; refusals as :class:`Refusal`. Campaigns are not yet validated.
    *frame_cycles* is ``{signal_id: DBC frame cycle ms}`` (``load_frame_cycles``); every input with a
    ``sample_interval_ms`` must be in it (``SAMPLE_INTERVAL_INVALID`` otherwise, never a silent skip).
    """
    frame_cycles = frame_cycles or {}
    campaigns: list = []
    skips: list = []
    refusals: list = []
    sources: dict = {}  # campaignId -> event_ids that compiled to it
    for row in sorted((r for r in rows if "car_form" in r), key=lambda r: str(r.get("event_id"))):
        try:
            inputs, car = _check_row(row)
            _check_units(row, catalog_idx)
            name = event_name(str(row["event_id"]))
            hist = row_history_ms(row)
            severity = row_severity(row)
            floor = row_min_interval_floor(row)
            interval_ms = car.get("minimumIntervalMs", floor)
            if not isinstance(interval_ms, int) or isinstance(interval_ms, bool):
                raise Refusal(str(row["event_id"]), "CAR_FORM_INVALID",
                              f"car_form.minimumIntervalMs {interval_ms!r} must be an integer")
            if severity == "P0" and interval_ms > P0_MAX_TRIGGER_INTERVAL_MS:
                raise Refusal(str(row["event_id"]), P0_TRIGGER_INTERVAL_INVALID,
                              f"car_form.minimumIntervalMs {interval_ms} is above {P0_MAX_TRIGGER_INTERVAL_MS}: FWE "
                              "evaluates no trigger for that long after it loads the car's campaigns (agent start, "
                              "any campaign change), so a P0 event then is held that long (prompt 460)")
            if interval_ms < floor:
                raise Refusal(str(row["event_id"]), TRIGGER_INTERVAL_TOO_SHORT,
                              f"car_form.minimumIntervalMs {interval_ms} is below {floor} (the base "
                              f"{MIN_TRIGGER_INTERVAL_MS} ms, or a NOTICE rule's {hist} ms history): a car could "
                              "re-trigger faster than once a second or inside the window it just uploaded")
            if is_geofence_row(row) and interval_ms > MOVED_MAX_TRIGGER_INTERVAL_MS:
                raise Refusal(str(row["event_id"]), MOVED_TRIGGER_INTERVAL_INVALID,
                              f"car_form.minimumIntervalMs {interval_ms} is above {MOVED_MAX_TRIGGER_INTERVAL_MS}: "
                              "FWE evaluates no trigger for that long after it loads the car's campaigns (agent "
                              "start, any campaign change), so a tow starting then is held that long and its "
                              "upload falls further behind the cloud feed's 60 s hold (prompt 453)")
            overrides = _sample_intervals(row, car, inputs, catalog_idx, frame_cycles)
            signal_options: dict = {}
            for sid in inputs:
                interval = overrides.get(sid) or (catalog_idx.get(sid) or {}).get("cycle_ms")
                if not interval or interval <= 0:
                    raise Refusal(str(row["event_id"]), "SAMPLE_INTERVAL_UNKNOWN",
                                  f"signal {sid} has no catalog cycle_ms and no car_form.sample_interval_ms")
                # An override below the frame cycle still yields at most one sample per frame (S2/W1, cycle 3).
                rate = max(interval, frame_cycles[sid]) if sid in overrides else interval
                if sid not in overrides:  # half-cycle rule (t71 c1 W2); the buffer keeps the catalog rate
                    interval = default_sample_interval(interval, frame_cycles.get(sid))
                signal_options[str(sid)] = {
                    "maxSampleCount": max_sample_count(buffer_ms(row), rate),
                    "minimumSamplingIntervalMs": interval,
                }
            total = sum(o["maxSampleCount"] for o in signal_options.values())
            if total > FULL_SAMPLE_TOTAL_CAP:
                raise Refusal(str(row["event_id"]), SAMPLE_BUFFER_OVER_TOTAL,
                              f"summed maxSampleCount {total} exceeds the full-sample record's "
                              f"{FULL_SAMPLE_TOTAL_CAP} (FWTelemetryProcessor.FULL_SAMPLE_TOTAL_CAP): the processor "
                              "would cut the oldest samples; lengthen sample_interval_ms or shorten the windows")
            gate = row_powertrains(row)
            if gate is not None:
                known = sorted(set(MANIFEST_POWERTRAINS.values()))
                bad = sorted(p for p in gate if p not in known)
                if bad:
                    raise Refusal(str(row["event_id"]), POWERTRAIN_UNKNOWN,
                                  f"powertrains {bad} not in the manifest powertrain mapping {known}")
                unknown = sorted(m for m in models if models[m].get("powertrain") is None)
                if unknown:
                    raise Refusal(str(row["event_id"]), POWERTRAIN_UNKNOWN,
                                  f"the row runs on powertrains {list(gate)} but models {unknown} have no known "
                                  f"manifest powertrain (one of {sorted(MANIFEST_POWERTRAINS)})")
        except Refusal as exc:
            refusals.append(exc)
            continue
        scheme = {
            "type": "CONDITION_BASED",
            "conditionExpression": car["condition"],
            "triggerMode": "RISING_EDGE",
            "minimumIntervalMs": interval_ms,
            "postTriggerCollectionDuration": car.get("postTriggerCollectionDuration", 0),
            "priority": car.get("priority", _DEFAULT_PRIORITY),
            "signalOptions": signal_options,
        }
        compiled_before = len(campaigns)
        for model in sorted(models):
            powertrain = models[model].get("powertrain")
            if gate is not None and powertrain not in gate:
                skips.append((name, model, f"powertrain {powertrain} not in [{', '.join(gate)}]"))
                continue
            decoded = models[model]["signal_ids"]
            missing = [sid for sid in inputs if sid not in decoded]
            if missing:
                skips.append((name, model, missing))
                continue
            ref = models[model]["ref"]
            sources.setdefault(f"{name}#{ref}", []).append(str(row["event_id"]))
            campaigns.append({
                "campaignId": f"{name}#{ref}",
                "campaignName": name,
                "status": "ACTIVE",
                "targetArn": "template",
                "description": f"Car trigger for {row['event_id']} on {model} (compile_critical_campaigns)",
                "collectionScheme": json.loads(json.dumps(scheme)),
                "signalsToCollect": list(inputs),
                "owner": _OWNER,
                "restrictToDecoderManifest": ref,
            })
        if len(campaigns) == compiled_before:
            refusals.append(Refusal(str(row["event_id"]), NO_MODEL_DECODES_INPUTS,
                                    f"no model manifest decodes every input {inputs}; the row compiles to nothing"))
    for cid, event_ids in sorted(sources.items()):
        if len(event_ids) > 1:
            refusals.append(Refusal(event_ids[0], "DUPLICATE_CAMPAIGN_ID",
                                    f"{cid} is compiled from {len(event_ids)} rows ({event_ids}): one would overwrite "
                                    "the other and the sync ID would map to more than one event"))
    campaigns.sort(key=lambda c: c["campaignId"])
    return campaigns, skips, refusals


# ---------------------------------------------------------------------------
# Coverage plan (spec D7, T7.2): the car column's static half
# ---------------------------------------------------------------------------

# main_api ships this file; GET /api/v1/critical-events/coverage joins it with each car's model (vehicle row) and
# the campaign status table. Regenerate with ``--write-coverage-plan``; test_critical_car_coverage_plan.py fails
# while the committed copy differs from what the checked-in rows, catalog and manifests compile to.
COVERAGE_PLAN_PATH = os.path.join(
    _REPO_ROOT, "modules", "cms_ui", "source", "handlers", "main_api", "critical_car_coverage.json")
COVERAGE_PLAN_NOTE = ("Generated by deployment/scripts/compile_critical_campaigns.py --write-coverage-plan from the "
                      "checked-in rule rows, signal catalog and FWE model manifests. Do not edit.")


def is_window_only(condition: str) -> bool:
    """True when every ``signal(x)`` in *condition* sits inside a window function (``last_window_*`` /
    ``prev_last_window_*``) and there is at least one. FWE without patch 6 treats such a condition as static and
    never evaluates it (CMS issue ``2026-12-05-fwe-window-condition-never-fires``)."""
    if not _WINDOW_RE.search(condition):
        return False
    return re.search(r"\bsignal\s*\(", _WINDOW_RE.sub("", condition)) is None


def catalog_names(catalog: list) -> dict:
    """``{signal_id: signal_name}`` for catalog rows with both."""
    return {int(i["signal_id"]): str(i["signal_name"]) for i in catalog
            if i.get("signal_id") not in (None, "") and i.get("signal_name")}


def coverage_plan(rows: list, models: dict, catalog_idx: dict, names: dict,
                  frame_cycles: dict | None = None) -> dict:
    """The per-event, per-model car plan main_api's coverage route reads (spec D7).

    ``events[event_id]``:
      * no ``car_form``, ``rule_type`` other than ``condition``: ``{"carForm": false, "notCarExpressible": <reason>}``
      * no ``car_form``, ``condition``: ``{"carForm": false}`` (cloud only; the route shows no car state)
      * ``car_form``: ``{"carForm": true, "campaignName", "windowOnly", "inputs": [{"signalId", "name"}], "models": {model: ...}}``
        with each model ``{"state": "COULD_RUN", "campaignId"}``, ``{"state": "NOT_DECODED", "missing":
        [{"signalId", "name"}]}`` or ``{"state": "NOT_APPLICABLE", "reason"}`` (powertrain gate).
    Rows without ``rule_type`` and geofence-family rows (even ``vehicle_moved``, which has a car trigger since
    T7.2: its coverage is the fence-list coverage, spec D5/R1) are not critical-event rules here and are left out.
    Raises ValueError when any ``car_form`` row is refused: the plan is only written for rows that compile.
    """
    campaigns, skips, refusals = compile_rows(rows, models, catalog_idx, frame_cycles)
    if refusals:
        raise ValueError("; ".join(f"{r.event_id} {r.code}" for r in refusals))
    by_name: dict = {}
    events: dict = {}
    for row in sorted(rows, key=lambda r: str(r.get("event_id"))):
        # _check_row's default: a car_form row without rule_type compiles as a condition (review t72 c1 S1).
        rule_type = row.get("rule_type", "condition") if "car_form" in row else row.get("rule_type")
        if rule_type is None or is_geofence_row(row):
            continue
        event_id = str(row["event_id"])
        if "car_form" not in row:
            entry: dict = {"carForm": False}
            if rule_type not in CAR_EXPRESSIBLE_RULE_TYPES:
                entry["notCarExpressible"] = f"rule_type {rule_type} runs only in the cloud"
            events[event_id] = entry
            continue
        name = event_name(event_id)
        entry = {
            "carForm": True,
            "campaignName": name,
            "windowOnly": is_window_only(row["car_form"]["condition"]),
            "inputs": [{"signalId": sid, "name": names.get(sid, "")} for sid in _rule_inputs(row)],
            "models": {},
        }
        events[event_id] = entry
        by_name[name] = entry
    for c in campaigns:
        if c["campaignName"] not in by_name:
            continue  # a geofence row's campaign (T7.2): compiled, not in the plan
        model = next(m for m in models if models[m]["ref"] == c["restrictToDecoderManifest"])
        by_name[c["campaignName"]]["models"][model] = {"state": "COULD_RUN", "campaignId": c["campaignId"]}
    for name, model, missing in skips:
        if name not in by_name:
            continue
        if isinstance(missing, str):
            by_name[name]["models"][model] = {"state": "NOT_APPLICABLE", "reason": missing}
        else:
            by_name[name]["models"][model] = {
                "state": "NOT_DECODED",
                "missing": [{"signalId": sid, "name": names.get(sid, "")} for sid in missing],
            }
    for entry in by_name.values():
        entry["models"] = dict(sorted(entry["models"].items()))
    return {"_note": COVERAGE_PLAN_NOTE, "events": events}


def coverage_plan_text(plan: dict) -> str:
    """The committed file's exact bytes."""
    return json.dumps(plan, indent=2, sort_keys=True) + "\n"


def validate_campaigns(campaigns: list, models: dict, catalog_idx: dict) -> tuple:
    """Run ``validate_campaign_content`` on every row against its model's manifest.

    Returns ``(validated_rows, errors)``; rows carry the validator's normalized content, errors are
    ``(campaignId, code, message)``.
    """
    by_ref = {m["ref"]: m for m in models.values()}
    catalog_ids = frozenset(catalog_idx)
    out: list = []
    errors: list = []
    for c in campaigns:
        decoded = by_ref[c["restrictToDecoderManifest"]]["signal_ids"]
        string_ids = frozenset(s for s in decoded if (catalog_idx.get(s) or {}).get("string"))
        vr = campaign_validation.validate_campaign_content(
            {"collectionScheme": c["collectionScheme"], "signalsToCollect": c["signalsToCollect"]},
            catalog_signal_ids=catalog_ids,
            manifest_signal_ids=decoded,
            string_signal_ids=string_ids,
            campaign_name=c["campaignName"],
        )
        if vr.errors:
            errors.extend((c["campaignId"], code, msg) for code, msg in vr.errors)
            continue
        out.append({**c, "collectionScheme": vr.normalized["collectionScheme"],
                    "signalsToCollect": vr.normalized["signalsToCollect"]})
    return out, errors


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def to_wire(value):
    """A plain JSON value in DynamoDB's typed JSON (what ``aws dynamodb scan`` prints)."""
    if isinstance(value, bool):
        return {"BOOL": value}
    if isinstance(value, (int, float)):
        return {"N": str(value)}
    if isinstance(value, str):
        return {"S": value}
    if isinstance(value, list):
        return {"L": [to_wire(v) for v in value]}
    if isinstance(value, dict):
        return {"M": {k: to_wire(v) for k, v in value.items()}}
    if value is None:
        return {"NULL": True}
    raise TypeError(f"no wire form for {type(value).__name__}")


def _dump(path: str, obj) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, sort_keys=True, ensure_ascii=False)
        fh.write("\n")


def java_command(java_dir: str) -> tuple:
    """``(env, argv)`` for ``CampaignSchemeValidatorLiveRowsTest`` over one model's files (run in modules/flink)."""
    d = os.path.abspath(java_dir)
    env = {
        "LIVE_ROWS_FILE": os.path.join(d, "rows.json"),
        "LIVE_MANIFEST_IDS_FILE": os.path.join(d, "manifest_ids.txt"),
        "LIVE_STRING_IDS_FILE": os.path.join(d, "string_ids.txt"),
        "LIVE_FEATURES_FILE": os.path.join(d, "features.json"),
    }
    # The explicit skip flags override a -DskipTests / -Dmaven.test.skip=true in MAVEN_OPTS or MAVEN_ARGS, which would
    # otherwise make mvn exit 0 with no test run (security review g6 T6.2/T6.3).
    argv = ["mvn", "-o", "-q", "test", f"-Dtest={JAVA_TEST}", "-DfailIfNoTests=false",
            "-DskipTests=false", "-Dmaven.test.skip=false"]
    return env, argv


def write_java_files(out_dir: str, campaigns: list, models: dict, catalog_idx: dict) -> list:
    """Write per-model ``java/<ref>/`` files under *out_dir*. Returns the java dirs written, sorted."""
    caps = {
        "features": dict(campaign_validation._agent_config().get("features", {})),
        "store_and_forward": dict(campaign_validation._agent_config().get("store_and_forward", {})),
    }
    by_ref = {m["ref"]: m for m in models.values()}
    dirs: list = []
    for ref in sorted({c["restrictToDecoderManifest"] for c in campaigns}):
        d = os.path.join(out_dir, "java", ref)
        os.makedirs(d, exist_ok=True)
        decoded = sorted(by_ref[ref]["signal_ids"])
        rows = [c for c in campaigns if c["restrictToDecoderManifest"] == ref]
        _dump(os.path.join(d, "rows.json"), {"Items": [to_wire(r)["M"] for r in rows]})
        with open(os.path.join(d, "manifest_ids.txt"), "w", encoding="utf-8") as fh:
            fh.write(" ".join([ref] + [str(s) for s in decoded]) + "\n")
        with open(os.path.join(d, "string_ids.txt"), "w", encoding="utf-8") as fh:
            fh.write(" ".join(str(s) for s in decoded if (catalog_idx.get(s) or {}).get("string")) + "\n")
        _dump(os.path.join(d, "features.json"), caps)
        dirs.append(d)
    return dirs


def campaigns_document(campaigns: list, java_validated: bool) -> dict:
    """``campaigns.json``'s content: the rows plus whether ``CampaignSchemeValidator`` passed them."""
    return {
        "metadata": {
            "java_validated": java_validated,
            "validators": ["campaign_validation"] + (["CampaignSchemeValidator"] if java_validated else []),
            **({} if java_validated else {"warning": NOT_JAVA_VALIDATED}),
        },
        "campaigns": campaigns,
    }


def _run_java_check(dirs: list) -> list:
    """Run the Java validator per model dir. Returns the refs it refused (a missing mvn counts as a refusal)."""
    failed: list = []
    for d in dirs:
        env, argv = java_command(d)
        try:
            proc = subprocess.run(argv, cwd=FLINK_DIR, env={**os.environ, **env}, check=False)
            ok = proc.returncode == 0
        except OSError as exc:
            print(f"ERROR: could not run {argv[0]}: {exc}")
            ok = False
        if not ok:
            failed.append(os.path.basename(d))
    return failed


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _out_dir_error(out_dir: str) -> str | None:
    if os.path.lexists(out_dir) and not (os.path.isdir(out_dir) and not os.path.islink(out_dir)
                                         and not os.listdir(out_dir)):
        return f"--out-dir {out_dir} exists and is not an empty directory; pass a new or empty one"
    return None


def run(rows: list, models: dict, catalog_idx: dict, out_dir: str | None = None, java_check: bool = True,
        frame_cycles: dict | None = None) -> int:
    """Compile, validate, print, write. Returns the exit code.

    With *out_dir*, everything is written to a temp dir beside it and moved into place only after every validator
    passed (the Java check unless *java_check* is false), so any refusal leaves *out_dir* absent or empty.
    """
    if out_dir:
        err = _out_dir_error(out_dir)
        if err:
            print(f"ERROR: {err}")
            return 2
    campaigns, skips, refusals = compile_rows(rows, models, catalog_idx, frame_cycles)
    for name, model, missing in skips:
        if isinstance(missing, str):
            print(f"SKIP {name} {model}: {missing}")
        else:
            print(f"SKIP {name} {model}: manifest does not decode inputs {missing}")
    if refusals:
        for r in refusals:
            print(f"REFUSED {r.event_id} {r.code}: {r.message}")
        print(f"FAIL: {len(refusals)} rule row(s) refused; nothing written")
        return 2
    validated, errors = validate_campaigns(campaigns, models, catalog_idx)
    if errors:
        for cid, code, msg in errors:
            print(f"INVALID {cid} {code}: {msg}")
        print(f"FAIL: {len(errors)} validation error(s); nothing written")
        return 2
    if not validated:
        print("No rule row carries car_form; nothing to compile.")

    def print_ok() -> None:
        for c in validated:
            counts = {k: v["maxSampleCount"] for k, v in sorted(c["collectionScheme"]["signalOptions"].items())}
            print(f"ok {c['campaignId']} signals={c['signalsToCollect']} maxSampleCount={counts} "
                  f"postTrigger={c['collectionScheme']['postTriggerCollectionDuration']}")

    if not out_dir:
        print_ok()
        print(f"Python validator only ({NOT_JAVA_VALIDATED}): pass --out-dir to write and run the Java check")
        return 0

    final = os.path.abspath(out_dir)
    parent = os.path.dirname(final)
    os.makedirs(parent, exist_ok=True)
    stage = tempfile.mkdtemp(prefix=f".{os.path.basename(final)}.", dir=parent)
    try:
        dirs = write_java_files(stage, validated, models, catalog_idx)
        for d in dirs:
            env, argv = java_command(os.path.join(final, os.path.relpath(d, stage)))
            print(f"\nJava check command (from repo root), {os.path.basename(d)}:")
            print("  cd modules/flink && " + " ".join(f"{k}={v}" for k, v in env.items()) + " \\")
            print("    " + " ".join(argv))
        if java_check:
            failed = _run_java_check(dirs)
            if failed:
                print(f"FAIL: Java validator refused rows for {failed}; nothing written")
                return 2
        else:
            print(f"WARNING: --no-java-check: output is {NOT_JAVA_VALIDATED}; "
                  "T8.1 must not write it to staging without the Java check")
        _dump(os.path.join(stage, "campaigns.json"), campaigns_document(validated, java_check))
        if os.path.isdir(final):
            os.rmdir(final)  # empty (checked above); os.replace onto a directory needs it gone or empty
        os.replace(stage, final)
        stage = None
    finally:
        if stage:
            shutil.rmtree(stage, ignore_errors=True)
    print_ok()
    print(f"Wrote {os.path.join(out_dir, 'campaigns.json')}"
          + ("" if java_check else f" ({NOT_JAVA_VALIDATED})"))
    return 0


def main(argv: list | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--rows", help="JSON list of rule rows (default: seed_critical_events.ROWS)")
    p.add_argument("--out-dir", help="Write campaigns.json and the Java validator's files here")
    p.add_argument("--no-java-check", action="store_true",
                   help="With --out-dir, skip CampaignSchemeValidatorLiveRowsTest (output labelled not Java-validated)")
    p.add_argument("--write-coverage-plan", nargs="?", const=COVERAGE_PLAN_PATH, metavar="PATH",
                   help="Write the coverage route's car plan (default: main_api/critical_car_coverage.json) and exit")
    args = p.parse_args(argv)
    catalog = load_catalog()
    if args.write_coverage_plan:
        try:
            plan = coverage_plan(load_rule_rows(args.rows), load_model_signals(catalog), catalog_index(catalog),
                                 catalog_names(catalog), load_frame_cycles(catalog))
        except ValueError as exc:
            print(f"FAIL: rows refused, coverage plan not written: {exc}")
            return 2
        with open(args.write_coverage_plan, "w", encoding="utf-8") as fh:
            fh.write(coverage_plan_text(plan))
        print(f"Wrote {args.write_coverage_plan}")
        return 0
    return run(load_rule_rows(args.rows), load_model_signals(catalog), catalog_index(catalog),
               out_dir=args.out_dir, java_check=not args.no_java_check, frame_cycles=load_frame_cycles(catalog))


if __name__ == "__main__":
    sys.exit(main())
