# FWE source patches

Patches applied to `aws/aws-iot-fleetwise-edge` at the pinned `FWE_VERSION` by
`services/simulation/Dockerfile.fwe`. Patches 1–3 are still inline `sed` calls in that
Dockerfile; patch files live here from 0004 onward, because a diff of several hunks across
several files is not something `sed` should be asked to do — a non-matching `sed` silently
ships an unpatched binary.

The pinned version is FWE `v1.3.5` (`FWE_VERSION`), and the build fails unless the tag still names commit
`d5933ee25f097f95f991fb66b243f88637705ddc` (`FWE_COMMIT`). Patches 1-4 apply to v1.3.5 unchanged;
the anchor counts are the same as in v1.3.2 (`docs/tech.md` § "FWE agent v1.3.2 → v1.3.5"). Patches 5-8 were written
against v1.3.5 for the store-and-forward build and beyond (`docs/tech.md` § "FWE agent build flags: custom functions and store
and forward").

Every patch is paired with a build-time check that fails the build if it did not land, and those
checks count occurrences rather than test presence. For patch 4, `grep -q 'disconnect();'` passes
against unpatched source, because the success path already calls it.
`services/simulation/tests/test_fwe_dockerfile.py`, `test_fwe_patch_0004.py`, `test_fwe_patch_0005.py`, `test_fwe_patch_0006.py`, `test_fwe_patch_0007.py` and `test_fwe_patch_0008.py` fail if
a check is removed, moved after the dependency layer, or turned into a presence check.

| Patch | Applied by | Fixes | Build check (counts) | Upstream status |
|---|---|---|---|---|
| 1 | `sed` in `Dockerfile.fwe` | Remove command-response accepted/rejected subscriptions that error under a custom topic prefix | before: 1 of each anchor; after: 0 `commandResponse{Accepted,Rejected}Topic` | Not filed — deployment-specific |
| 2 | `sed` | Extend `RemoteDiagnosticDataSource::mSignalNames` from 3 hardcoded ECUs to 9 | 1 nine-entry line; 1 `mSignalNames{` | Not filed — demo-specific; v1.3.5 still hardcodes 3 |
| 3 | `sed` | `mIsExtendedId` for 29-bit CAN IDs, so ECU9 can bind | 1 patch line; 1 `mIsExtendedId` | Not filed |
| 4 | `git apply` | Close the ISO-TP socket on the UDS request error paths | 3 `disconnect();`; 2 `close( mSocket );` | **PR draft below — worth filing** |
| 5 | `git apply` | Store and forward without IoT Jobs: delete the eight IoT Jobs receivers and `IoTJobsDataRequestHandler`, so stored data uploads only on the car's upload conditions and no Jobs topic is subscribed | 0 `mTopicConfig->…Job…`; 0 `IoTJobsDataRequestHandler>(`; 1 `StreamManager`; 1 `StreamForwarder` | Not filed — deployment-specific (CMS keeps the edge off IoT Jobs) |
| 6 | `git apply` | Treat a `WINDOW_FUNCTION` node as non-static so a window-function-only condition is re-evaluated after each window update, not just at matrix handover | 1 `ExpressionNodeType::WINDOW_FUNCTION` in `src/InspectionMatrixExtractor.cpp` (0 before) | **PR draft below — worth filing** |
| 7 | `git apply` | SOME/IP without AWS IoT Device Shadow: delete the `DeviceShadowOverSomeip` bootstrap block in `IoTFleetWiseEngine::connect()`, so one config key can't subscribe the edge to `deviceShadowTopicPrefix + "#"`; the SOME/IP data source and command dispatcher stay (spec `2026-12-02-fwe-edge-interfaces` D8) | 0 `make_shared<DeviceShadowOverSomeip>(`, 0 `deviceShadowPrefix + "#"`, 1 `make_unique<SomeipDataSource>(`, 1 `make_shared<SomeipCommandDispatcher>(` | Not filed — deployment-specific |
| 8 | `git apply` | CMake only: let FWE install its library with MicroPython. Puts `micropython_embed` in the `AwsIotFweTargets` export set (library build only) and wraps the MicroPython include paths in a quoted `$<BUILD_INTERFACE:...>`. This image's executable build is unchanged; it is applied so the builder stage stays the same as the SDV guidance's agent image, whose library build needs it (spec `2026-12-23-fwe-python-custom-functions`, user sign-off 2026-12-23) | 1 wrapped `fwe` include, 0 unwrapped; 1 wrapped `micropython_embed` include, 0 unwrapped; 1 `install(TARGETS micropython_embed` | Not filed — worth an upstream issue (any library consumer with MicroPython hits it) |

<!-- verify: grep -c 'mTopicConfig->[a-zA-Z]*[Jj]ob' <FWE v1.3.5 checkout>/src/IoTFleetWiseEngine.cpp  # 8 receivers before patch 5 (docs/tech.md § "FWE agent build flags") -->

---

## Patch 4 — upstream PR draft

`0004-close-isotp-socket-on-uds-error-paths.patch` is a genuine upstream bug, not a
deployment-specific workaround: it affects any consumer of `ExampleUDSInterface` that polls DTCs
against an ECU which may not answer. `main` (v1.3.5) still has both omissions, verified
2026-09-28. The patch file's own header is written to serve as the PR description; the commit
message below is what to use.

**Target**: `https://github.com/aws/aws-iot-fleetwise-edge` — read CONTRIBUTING.md first; the
project asks for an issue before a PR for anything non-trivial, and may want the reproduction
detail in the issue rather than the PR body.

**Title**: `fix(uds): close the ISO-TP socket on executeRequest error paths`

**Body**: the patch header, verbatim. It already carries the mechanism, the per-socket cost, the
measured rate, the reconciliation showing the count equals the process's open descriptors, and the
note that `ss -f can` reports zero throughout.

**Points a reviewer will probably raise, and the answers:**

1. *"Why not fix the destructor?"* — `ISOTPOverCANSenderReceiver` is held **by value** in
   `OBDOverCANECU` (`include/aws/iotfleetwise/OBDOverCANECU.h`), and the class has implicitly
   generated copy operations. A destructor that closed `mSocket` would risk a double close on any
   copy. Offer it as a follow-up: delete the copy operations, then move the close into the
   destructor and remove all three explicit calls including the pre-existing ones. That is the
   better end state and a larger change than this fix.
2. *"Is the broadcast branch affected too?"* — Yes, and this patch deliberately does not touch it.
   In `executeRequest()` with `targetAddress == -1`, both loops disconnect unconditionally, but the
   `if ( openPhysicalConnection.empty() ) { ... return false; }` early return above them leaves
   `openFunctionalConnection`'s sockets open. Narrower trigger (functional opens succeeding while
   every physical open fails) and self-reinforcing under the ENOMEM this leak produces. Happy to
   add it to the PR if the maintainers prefer one change.
3. *"Can you add a test?"* — The repo's existing `ExampleUDSInterface` tests use a vcan interface.
   A regression test would open a socket against an address nothing answers, assert the `can_isotp`
   module refcount (or `/proc/net/can/rcvlist_*`) returns to its baseline, and would have caught
   this. Worth offering; it needs `can_isotp` loaded, which is already a test prerequisite.

**Reproduction to include** (measured on AWS Graviton `t4g.medium`, AL2023, kernel
`6.1.186-228.376`, one agent against nine simulated ECUs on a vcan interface, DTC polling on a
campaign schedule):

| | v1.3.2 unpatched | with this patch |
|---|---|---|
| `connected to IF` / `disconnected from IF` in the agent log | 150 / 6 | 44 / 44 |
| `can_isotp` module refcount | 144 after 25 min; 1,241 after ~4 h | 0 |
| `SUnreclaim` | 443 MB and climbing | 123 MB, flat |
| open CAN socket descriptors on the process | 1,243 | 2 |

About 320 leaked sockets an hour under that load; ENOMEM at roughly 2.5 days on a 4 GB host, at
which point every `openCANChannelPort()` fails and UDS diagnostics stop.

**Not yet filed.** Whoever files it should link the CMS-side issue only if that repository is
public by then — `issues/2026-08-04-can-rcvlist-orphaned-filter-leak/` is internal at time of
writing, and the PR body must stand alone without it.

---

## Patch 6 — upstream PR draft

`0006-window-function-condition-not-static.patch` is a genuine upstream bug: any
campaign whose condition is built entirely from window functions and constants (no
plain `SIGNAL` node) will never fire on any FWE deployment, regardless of cadence,
because a static condition is evaluated once per matrix handover, after `clear()`.
The same gap affects fetch and forward (upload) conditions: a `TIME_BASED`
store-and-forward campaign whose upload condition is a window function over a signal
will also never fire its upload condition, because the extractor passes the main
condition's `isStaticCondition` by reference during fetch/forward traversal. `main`
(v1.3.5) has the same lines. The patch file's header is written to serve as the PR
description.

**Target**: `https://github.com/aws/aws-iot-fleetwise-edge` — read CONTRIBUTING.md
first; file an issue before a PR for anything non-trivial.

**Title**: `fix(inspection): treat WINDOW_FUNCTION node as non-static so window-only conditions are re-evaluated`

**Body**: the patch header, verbatim. It carries the mechanism, the reproduction
(staging agent, four drives, zero uploads), the fetch/forward gap, and the note that
the existing tests bypass the extractor.

**Points a reviewer will probably raise, and the answers:**

1. *"Why not handle this in the engine rather than the extractor?"* — The extractor
   is the right place: it owns the mapping from expression-tree shape to
   `isStaticCondition`. Fixing it there means every code path that calls
   `buildInspectionMatrix` gets the fix for free, and no engine logic changes.
2. *"Could a window-function node ever appear without signal data?"* — Yes, and
   it's harmless. A `WINDOW_FUNCTION` node carries a `signalID`; if that signal
   isn't in the scheme's `signal_information`, `updateWindow` never receives data
   for it. The window evaluates to undefined (false). Treating it as dynamic is
   still correct: its value would change if data arrived.
3. *"Are there other node types with the same problem?"* — `CUSTOM_FUNCTION` and
   `IS_NULL_FUNCTION` nodes are already handled via `alwaysEvaluateCondition`
   (lines 215-229; `IS_NULL_FUNCTION` has its own block at lines 225-229, not the
   custom-function block). `WINDOW_FUNCTION` is the only type that carries a signal
   reference implicitly and was not in either branch. One related gap that is NOT
   fixed here: the fetch and forward traversal (`:369`, `:393`) discards
   `alwaysEvaluateCondition`, so a custom function or `IS_NULL_FUNCTION` that
   appears only in an upload condition doesn't force evaluation. CMS doesn't need
   that fixed, but an upstream reviewer will find it.
4. *"Can you add a test?"* — The existing `CollectionInspectionEngineTest.cpp` sets
   `isStaticCondition` by hand; a regression test would go in
   `InspectionMatrixExtractorTest.cpp` and build a condition whose only signal
   reference is inside a `WINDOW_FUNCTION` node, then check that
   `isStaticCondition` is false after extraction.

**Not yet filed.**
