# Geofence engine interfaces (T2.2 red tests → T3.1 / T3.2)

Spec `.kiro/specs/2026-12-12-geofencing/spec.md` D2-D5. Package `com.cms.telemetry.criticalevents.geofence`
(`modules/flink/src/main/java/com/cms/telemetry/criticalevents/geofence/`). Java 11 (no records). Every class below
is `java.io.Serializable` and passes `InstantiationUtil.serializeObject` and `ClosureCleaner.clean`
(`FenceSerializabilityTest`).

Owner: T3.1 builds `FenceGeometry`, `FenceRule`, `FenceRuleBounds`, `FenceRefusal`, `FenceRow`, `FenceSource`.
T3.2 builds `ActiveHours`, `FenceState`, `FenceReading`, `FenceAction`, `FenceEvaluator` and uses T3.1's
`FenceRow`/`FenceRule`/`FenceGeometry` constructors (T3.2's tests build rows with them, not with the parser).

Tests written against this file: `FenceGeometryTest`, `FenceSourceTest`, `FenceStateTest`, `ActiveHoursTest`,
`FenceRulesTest` (enter/exit only; dwell and speed come with 2a), `FenceSerializabilityTest`. Test fixtures:
`FenceFixtures` (DynamoDB items, rows, readings).

## FenceGeometry (T3.1)

```java
public final class FenceGeometry implements Serializable {
    public enum Shape { CIRCLE, POLYGON }
    public static final double EARTH_RADIUS_KM = 6371.0;
    public static double haversineKm(double lat1, double lng1, double lat2, double lng2);
    /** Throws IllegalArgumentException (message contains "radius") unless 0.05 <= radiusKm <= 100. */
    public static FenceGeometry circle(double centerLat, double centerLng, double radiusKm);
    /** vertices: [lat, lng] pairs, closed implicitly. Throws IllegalArgumentException; checks in this order:
     *  distinct-vertex count 3..100 ("vertices"), an edge with |Δlng| > 180 ("antimeridian"),
     *  bounding box across outside 0.05..200 km ("bounding box"), two non-adjacent edges crossing ("self-intersect"). */
    public static FenceGeometry polygon(List<double[]> vertices);
    public Shape shape();
    public int vertexCount();                 // polygon: distinct vertices; circle: 0
    /** max(N-S extent, E-W extent at the box's middle latitude), km, on EARTH_RADIUS_KM. */
    public double boundingBoxAcrossKm();
    public boolean boundingBoxContains(double lat, double lng);
    /** circle: haversine <= radius; polygon: bounding-box pre-check, then ray cast on lat/lng. */
    public boolean contains(double lat, double lng);
}
```

## FenceRule, FenceRuleBounds, FenceRefusal (T3.1)

```java
public final class FenceRule implements Serializable {
    public FenceRule(String type, Map<String, Double> params, ActiveHours activeHours); // activeHours nullable
    public final String type;                 // "enter" | "exit" | "dwell" | "speed" | "arrival"
    public final Map<String, Double> params;  // e.g. "minutes", "limit_kph"
    public final ActiveHours activeHours;     // null = always
    /** Full catalog event ids (decision call 34, prompt 232): enter→critical_event.geofence_enter,
     *  exit→critical_event.geofence_exit, dwell→critical_event.geofence_dwell, speed→critical_event.geofence_speed,
     *  arrival→critical_event.geofence_missed_arrival. Short names in the prose below mean these ids. */
    public String eventId();
}

/** Allowed rule types and their parameter bounds, built by the engine from the catalog rows (D3). */
public final class FenceRuleBounds implements Serializable {
    /** key = rule type; value = param → {min, max} inclusive. A type with no params maps to an empty map. */
    public FenceRuleBounds(Map<String, Map<String, double[]>> boundsByType);
    /** No rule type allowed (catalog rows not loaded): FenceSource refuses the load (review cycle 1 W1). */
    public boolean isEmpty();
}

public final class FenceRefusal implements Serializable {
    public final String geofenceId;
    public final String ruleType;  // null = the whole fence was refused
    public final String reason;    // see reasons below
}
```

## FenceRow (T3.1)

```java
public final class FenceRow implements Serializable {
    public enum Scope { VEHICLE, FLEET, ALL }
    public FenceRow(String geofenceId, Scope scope, String vehicleId, String fleetId, String name, String kind,
                    ZoneId timezone, FenceGeometry geometry, List<FenceRule> rules, long version, long createdAtMs);
    public final String geofenceId; public final Scope scope; public final String vehicleId; public final String fleetId;
    public final String name; public final String kind; public final ZoneId timezone; public final FenceGeometry geometry;
    public final List<FenceRule> rules; public final long version; public final long createdAtMs;

    /** Parses one schema-2 DynamoDB item. row == null when the whole fence is refused. */
    public static ParseResult parse(Map<String, AttributeValue> item, FenceRuleBounds bounds);
    public static final class ParseResult implements Serializable {
        public final FenceRow row;                 // nullable
        public final List<FenceRefusal> refusals;  // never null
    }
}
```

Item shape (spec D2): `geofenceId` S, `schemaVersion` N, `scope` S (`vehicle`|`fleet`|`all`), `vehicleId` S, `fleetId`
S, `name` S, `shape` S (`circle`|`polygon`), `centerLat`/`centerLng`/`radiusKm` N, `polygon` L of L[N lat, N lng],
`kind` S, `timezone` S, `rules` L of M {`type` S, `minutes` N, `limit_kph` N, `active_hours` M {`days` L S,
`start` S, `end` S}}, `active` BOOL, `createdAt` S (ISO-8601 with offset, Python `isoformat()`), `version` N.

Refusal reasons (tests match with `contains`):

| Cause | Refuses | `reason` contains |
|---|---|---|
| `geofenceId` not `[A-Za-z0-9-]+` | fence | `geofenceId` |
| name empty after trim, > 40 chars, non-printable, `<>{}`, `://` (name is stored trimmed) | fence | `name` |
| bad geometry | fence | the `FenceGeometry` message (`radius`, `vertices`, `antimeridian`, `bounding box`, `self-intersect`) |
| rule with `active_hours` and no valid `timezone` | fence | `timezone` |
| no rules (counts 1 in `refusedRuleCount`) | fence | `rules: at least 1` |
| two rules of the same `type` | fence | `duplicate rule` |
| rule type not in bounds | rule | `unknown rule type` |
| parameter missing or outside bounds | rule | `<param> out of bounds` (e.g. `minutes out of bounds`) |
| every rule refused | fence (no extra refusal) | — |

## FenceSource (T3.1)

```java
public final class FenceSource implements Serializable {
    public static final long REFRESH_INTERVAL_MS = 60_000L;
    public static final long STALE_LIMIT_MS = 600_000L;
    public static final int MAX_ROWS = 10_000;
    public static final int MAX_FENCES_PER_CAR = 50;
    public static final String NOT_RECEIVED_REASON = "fence list not loaded";
    public static final String OVER_CAP_REASON = "more than 50 fences";
    public enum Status { LOADED, NOT_RECEIVED }

    public FenceSource(String tableName, EventRuleSource.TableScanner scanner, FenceRuleBounds bounds);
    public static TableScanner dynamoScanner(String region); // as EventRuleSource; not unit-tested
    /** First load; never throws (a failed load leaves the empty snapshot and counts FenceSourceStale). */
    public void open(long nowMs);
    /** Reloads when nowMs - lastAttemptMs >= REFRESH_INTERVAL_MS (failed attempts advance lastAttemptMs).
     *  Never null. A failed scan keeps the last good snapshot (staleCount++). More than MAX_ROWS schema-2 active
     *  rows: the load is refused whole, the last good snapshot kept (overCapCount++). */
    public Snapshot current(long nowMs);
    /** NOT_RECEIVED when nothing was ever loaded, or nowMs - lastGoodLoadMs >= STALE_LIMIT_MS. */
    public Status status(long nowMs);
    public long staleCount();    // metric FenceSourceStale
    public long overCapCount();  // metric FenceSourceOverCap
    /** Paginated Scan following LastEvaluatedKey. */
    public static List<Map<String, AttributeValue>> scanAll(DynamoDbClient client, String tableName);

    public static final class Snapshot implements Serializable {
        public final long loadedAtMs;            // -1 before the first good load
        public final int refusedRuleCount;       // metric GeofenceRulesRefused; a fence refused whole counts all its rules
        public final List<FenceRefusal> refusals;
        public int size();                       // fences loaded
        public List<FenceRow> byVehicle(String vehicleId);  // scope VEHICLE rows naming the car
        public List<FenceRow> byFleet(String fleetId);      // scope FLEET rows
        public List<FenceRow> all();                        // scope ALL rows
        /** car + its fleet (fleetId nullable) + all, oldest first by createdAtMs (tie: geofenceId),
         *  first MAX_FENCES_PER_CAR kept, the rest listed in notApplicable. */
        public Lookup lookup(String vehicleId, String fleetId);
    }
    public static final class Lookup implements Serializable {
        public final List<FenceRow> fences;
        public final List<String> notApplicable;  // geofenceIds over the cap, oldest first
    }
}
```

Rows without `schemaVersion == 2`, or with `active != true`, are skipped silently (not counted, not refused).

Empty or null `FenceRuleBounds` refuse every load: the last snapshot is kept, `staleCount++`, and `status` stays
`NOT_RECEIVED` when nothing was loaded before (review cycle 1 W1).

**Caller contract (T4.1):** the engine evaluates fences only when `status(now) == LOADED`; otherwise it leaves
`fence-state` untouched (no `FenceEvaluator.evaluate` call, so no `CLOSED_FENCE_CHANGED` closes) and reports fence
coverage `NOT_RECEIVED` (`NOT_RECEIVED_REASON`). Because the reload thread can publish between `current(now)` and
that check (F68.2), the engine also requires the snapshot it evaluates to pass `Snapshot.evaluableAt(now)`: a good load
less than `STALE_LIMIT_MS` old (`freshAt`; `EMPTY` never is) parsed under bounds holding all five rule types
(`parsedWithAllRuleTypes`). So an EMPTY, old or partial-bounds snapshot is never evaluated under a newer LOADED,
full-bounds publish (security review f68-2 c1 W1, c2 W1).

**Caller contract (T4.1), future-dated readings (security review g3 cycle 1 W1):** the engine does not pass a record
to `FenceEvaluator` or `VehicleMovedEvaluator` when `recordCarTime - now > CriticalEventEngine.FUTURE_TOLERANCE_MS`
(5 s, the same guard as the location state at `CriticalEventEngine.java:313`), and counts each such record. Reason:
`FenceState.observe` drops any reading earlier than `lastReadingCarMs + 1 s` and `VehicleMovedEvaluator`'s hold can't
complete across a negative gap, so one reading dated in the future would freeze fence evaluation and blind
`vehicle_moved` for that car, silently, for as long as it reports. T4.1 test: replay the two review probes (learn
OUTSIDE, one OUTSIDE reading dated +1 year, then INSIDE readings; ignition-off anchor, one ignition-off 20 mph
reading dated +1 year, then ignition-off movement) and assert `geofence_enter` and `vehicle_moved` still OPEN; mutant
(drop the guard) must fail it.

## ActiveHours (T3.2)

```java
public final class ActiveHours implements Serializable {
    /** days: "MON".."SUN" (non-empty); start/end "HH:MM" 24 h, start != end. IllegalArgumentException otherwise. */
    public static ActiveHours parse(List<String> days, String start, String end);
    /** Converts epochMs to local time in zone. Start inclusive, end exclusive. end < start crosses midnight; the
     *  day that must be listed is the day the window STARTS (MON 20:00-06:00 covers Tue 02:00, not Mon 02:00).
     *  A local time skipped by spring-forward is never produced, so it is outside; a repeated (fall-back) local
     *  time is compared as a local time, so it is inside both times. */
    public boolean contains(long epochMs, ZoneId zone);
    public boolean crossesMidnight();
    public String label();  // "20:00-06:00"
}
```

## FenceState (T3.2) — keyed `MapState<String geofenceId, FenceState>` `fence-state`

Flink POJO rules: public no-arg constructor, fields reachable by getters/setters. Field set from D4 plus
`lastReadingCarMs` (store-and-forward and 1 s spacing) and `openEventIds` (which of this fence's episodes are open;
needed to close them on a version change).

```java
public final class FenceState implements Serializable {
    public enum Side { INSIDE, OUTSIDE, UNKNOWN }
    public enum Transition { NONE, LEARNED, ENTERED, EXITED }
    public static final int HYSTERESIS_READINGS = 2;
    public static final long MIN_READING_SPACING_MS = 1_000L;
    public FenceState();
    public static FenceState unknown(long fenceVersion);
    /** geofence_enter / geofence_dwell → INSIDE, geofence_exit → OUTSIDE (eventId added to openEventIds). */
    public static FenceState fromOpenMarker(String eventId, long fenceVersion);
    /** observed is INSIDE or OUTSIDE. Ignored (NONE, no field changes) when carTimeMs < lastReadingCarMs +
     *  MIN_READING_SPACING_MS. A reading on the current side resets pending. HYSTERESIS_READINGS consecutive
     *  readings on another side change it: from UNKNOWN → LEARNED, else ENTERED / EXITED; sideSinceCarMs = the
     *  completing reading's car time. */
    public Transition observe(long carTimeMs, Side observed);
    public Side getSide(); public long getSideSinceCarMs(); public Side getPendingSide(); public int getPendingCount();
    public long getFenceVersion(); public long getLastReadingCarMs(); public Set<String> getOpenEventIds();
    public void markOpen(String eventId); public void markClosed(String eventId);
}
```

`getPendingSide()` is null when nothing is pending; `getLastReadingCarMs()` is `Long.MIN_VALUE` on a new state.

## FenceReading, FenceAction, FenceEvaluator (T3.2)

```java
public final class FenceReading implements Serializable {
    public FenceReading(String vehicleId, long carTimeMs, Double lat, Double lng);  // lat/lng nullable
}

public final class FenceAction implements Serializable {
    public enum Kind { OPEN, CLOSE }
    public final Kind kind; public final String eventId; public final String geofenceId; public final String fenceName;
    public final long carTimeMs;
    public final String closeStatus;  // CLOSE only: "CLEARED" | "CLOSED_FENCE_CHANGED"; null for OPEN
    public final String activeHours;  // OPEN with a gated rule: ActiveHours.label(); else null
    public String subject();          // eventId + "@" + geofenceId (D4 episode subject)
}

/** Plain class, no Flink wiring (T3.2). The engine calls it per record with the car's fence-state entries. */
public final class FenceEvaluator implements Serializable {
    public FenceEvaluator();
    /** |lat| <= 90, |lng| <= 180, both non-null and finite. */
    public static boolean validLocation(Double lat, Double lng);
    /** states is keyed by geofenceId and mutated in place. Returns actions in fence order; within a fence,
     *  CLOSEs before OPENs. */
    public List<FenceAction> evaluate(FenceReading reading, Map<String, FenceState> states, List<FenceRow> fences);
}
```

`evaluate` behaviour:
1. Invalid location → empty list, `states` untouched.
2. A state whose geofenceId is not in `fences` (deleted) → CLOSE `CLOSED_FENCE_CHANGED` for each open eventId, entry
   removed. (Note for T3.2/review: the caller passes `Lookup.fences`, so a fence pushed over the 50 cap looks
   deleted; record the call in `decisions.md`.)
3. A fence with no state → `FenceState.unknown(fence.version)`. A state whose version differs → CLOSE
   `CLOSED_FENCE_CHANGED` for each open eventId, then replaced by `unknown(fence.version)`; the reading is then
   observed by the new state.
4. `observe(carTimeMs, contains ? INSIDE : OUTSIDE)`. NONE → no action. LEARNED (cold start, side UNKNOWN) never
   opens; LEARNED INSIDE clears an open `geofence_exit` and `geofence_missed_arrival`, LEARNED OUTSIDE clears an open
   `geofence_enter`, `geofence_dwell` and `geofence_speed` (review cycle 1 W2: a restored speed marker names no side).
   ENTERED: CLOSE `geofence_exit` `CLEARED` if open; OPEN `geofence_enter` if the fence has an `enter` rule, it is
   not open, and its active hours (if any) contain the reading's car time in `fence.timezone`.
   EXITED: the mirror (CLOSE `geofence_enter`, OPEN `geofence_exit`). Clears are never gated. Opens and closes
   update `openEventIds`.

## T3.3 additions (dwell, speed) — `FenceRulesTest#dwell*+speed*`

Added by T2.2's remainder. Uses 2a's `com.cms.telemetry.criticalevents.HoldTracker` for both holds.

```java
public final class FenceReading implements Serializable {
    public FenceReading(String vehicleId, long carTimeMs, Double lat, Double lng);              // speed null
    /** speed nullable; speedUnit "mph" | "km/h" (catalog notation); converted to km/h (1 mph = 1.609344 km/h)
     *  before any comparison with limit_kph. */
    public FenceReading(String vehicleId, long carTimeMs, Double lat, Double lng, Double speed, String speedUnit);
}

public final class FenceAction implements Serializable {
    public enum Kind { OPEN, CLOSE, NOT_APPLICABLE }   // NOT_APPLICABLE added
    public final String reason;         // NOT_APPLICABLE only; e.g. "speed unit 'knots' not supported" (contains "speed unit")
    public final Double peakSpeedKph;   // OPEN geofence_speed only: max km/h over the held readings; else null
}
```

- **dwell** (`minutes`): opens `geofence_dwell` on the first reading with side INSIDE where car time - the entry's
  completing reading (`sideSinceCarMs`) >= `minutes` × 60 000, at least 2 readings. Once per stay. CLOSE `CLEARED` when
  the side becomes OUTSIDE (same reading as the EXITED transition). A new entry restarts the clock.
- **speed** (`limit_kph`): side INSIDE and speed (km/h) > `limit_kph` (at the limit is not over), held 10 s of car time
  with >= 2 readings → OPEN `geofence_speed`. CLOSE `CLEARED` after 30 s of car time inside at or below the limit
  (an over-limit reading restarts the 30 s), or when the side becomes OUTSIDE. Readings without speed don't count.
  A unit other than `mph` / `km/h` → a `NOT_APPLICABLE` action for `geofence_speed` (coverage reason), never an OPEN;
  an open speed episode then clears only when the car leaves the fence (accepted, review cycle 1 suggestion).
- Active hours gate OPENs only (the completing reading's car time in `fence.timezone`); clears are never gated. A
  gated OPEN carries `activeHours` = `ActiveHours.label()`.

## T3.4 — `VehicleMovedEvaluator` (`VehicleMovedTest`)

Package `com.cms.telemetry.criticalevents.geofence`. Plain classes, Java-serializable; `VehicleMovedState` is a Flink
POJO (public no-arg constructor, getters/setters) held in keyed state `parked-anchor` (one value per car).

```java
public final class MovedReading implements Serializable {
    /** ignitionOn: signal 60 (null = unknown, the reading does not count); speed + speedUnit ("mph" | "km/h") of
     *  signal 66; lat/lng nullable. */
    public MovedReading(String vehicleId, long carTimeMs, Boolean ignitionOn, Double speed, String speedUnit,
                        Double lat, Double lng);
}

public final class VehicleMovedState implements Serializable {
    public VehicleMovedState();
    public boolean hasAnchor(); public double getAnchorLat(); public double getAnchorLng();
    public boolean isOpen();
    // plus whatever T3.4 needs (last ignition-on location, a HoldTracker, clear progress); never copied to evidence
}

public final class MovedAction implements Serializable {
    public enum Kind { OPEN, CLOSE }
    public final Kind kind; public final String eventId; public final String form; public final long carTimeMs;
    public final String closeStatus;            // CLOSE: "CLEARED" | "EXPIRED"; OPEN: null
    public final Map<String, Object> evidence;  // never null; NO coordinates (no lat/lng/anchor/location keys or values)
}

public final class VehicleMovedEvaluator implements Serializable {
    public static final String EVENT_ID = "critical_event.vehicle_moved";
    public static final String FORM = "moving_ignition_off";
    public static final long HOLD_MS = 60_000L;
    public static final long CLEAR_IGNITION_ON_MS = 30_000L;
    public static final long CLEAR_STILL_MS = 600_000L;
    public static final long MAX_OPEN_MS = 86_400_000L;
    public VehicleMovedEvaluator();
    /** Mutates state. */
    public List<MovedAction> evaluate(MovedReading r, VehicleMovedState state);
}
```

- Anchor = location of the last ignition-on reading; set on the first ignition-off reading after it, cleared on the
  next ignition-on reading. No ignition-on reading seen (cold start) → no anchor, speed alone can open.
- Open: hold 60 s of car time, >= 2 readings, ignition off AND (speed > 5 mph, i.e. > 8.04672 km/h, OR haversine
  distance from the anchor > 200 m). Once per episode.
- Clear: ignition on for 30 s of car time, or speed 0 at an unchanged location for 600 s (movement restarts it).
  `CLOSE EXPIRED` on the first reading with car time - openedAt >= 24 h.
- Re-anchor (review cycle 1 Critical): on the stationary clear the anchor moves to the still location, and on EXPIRED
  to the reading's location (when it has one). A closed episode re-opens only on a new move > 200 m from there or
  > 5 mph, never every 11 minutes at a tow lot.
- Evidence: `peakSpeedMph` (speed opens) and `distanceMovedM` rounded to the nearest 100 m (distance opens).

## Fence episode keys — `FenceKeys` (`FenceEpisodeKeyTest`; T3.2 builds, T3.6 wires into `DynamoEpisodeStore`)

```java
public final class FenceKeys {
    public static String subject(String eventId, String geofenceId);                       // "critical_event.geofence_enter@gf-n01"
    /** geofenceId null → Episode.episodeKey(eventId, ms), byte-identical (golden). */
    public static String episodeKey(String eventId, String geofenceId, long openedAtCarMs); // "EP#<subject>#<ms>"
    public static String markerKey(String eventId, String geofenceId);                     // "OPEN#<subject>"
    public static String eventIdOf(String subject);       // strips "@…"; a non-fence subject is returned as is
    public static String geofenceIdOf(String subject);    // null for a non-fence subject
    /** {eventId S, geofenceId S} for a fence subject; no geofenceId for a non-fence one. DynamoEpisodeStore merges
     *  these into every new episode and marker item. */
    public static Map<String, AttributeValue> attributes(String subject);
}
```

## `fence-state` descriptor (`FenceSnapshotCompatTest`; decision 30)

```java
// in FenceState:
/** "fence-state", Types.STRING → Types.POJO(FenceState.class), TTL CriticalEventEngine.STATE_TTL_MS (7 days),
 *  UpdateType.OnReadAndWrite, NeverReturnExpired. The engine registers exactly this descriptor. */
public static MapStateDescriptor<String, FenceState> descriptor();
```

`TypeInformation.of(FenceState.class)` must be a `PojoTypeInfo`. Fixture
`src/test/resources/critical-events/engine-2a-hold.snapshot` was written once by `FenceSnapshotScenario.main` on the
2a engine; don't regenerate it with stage 3 code.

## Arrival (2b) — `ArrivalEvaluator` (`ArrivalTest`, enabled in T7.1)

The ignored test still compiles, so **T3.2 ships this class's signatures** (bodies may throw
`UnsupportedOperationException`) until 2b fills them in. The `arrival` window is the rule's `activeHours`
(`days`, `start`, `end`, window <= 12 h).

```java
public final class ArrivalEvaluator implements Serializable {
    public static final long NOTIFY_WITHIN_MS = 60_000L;
    public static final long LOCATION_STALE_MS = 1_800_000L;
    public ArrivalEvaluator();
    public static Long nextDeadlineMs(FenceRow fence, long nowMs);         // next window end > nowMs; null = no arrival rule
    public static Long earliestDeadlineMs(List<FenceRow> fences, long nowMs);
    public static long windowStartMs(FenceRow fence, long deadlineMs);
    public static long clearsAtMs(FenceRow fence, long deadlineMs);        // the next window's start
    /** lastInsideCarMs / lastLocationCarMs nullable. Inside during [start, end] → open false. */
    public Outcome onDeadline(FenceRow fence, long deadlineMs, long firedAtMs, Long lastInsideCarMs,
                              Long lastLocationCarMs, Double distanceToFenceM);
    public static final class Outcome implements Serializable {
        public final boolean open; public final boolean notified;   // notified: firedAtMs - deadlineMs <= 60 000
        public final String eventId;                                // "critical_event.geofence_missed_arrival"
        public final String geofenceId;
        public final Map<String, Object> evidence;  // distanceToFenceM (nearest 100), lastLocationAgeMs, locationStale
        public String subject();
    }
}
```

`FenceEvaluator` closes an open `geofence_missed_arrival` (`CLEARED`) when the side becomes INSIDE.

## Engine wiring (T4.1a, T4.1b) — `CriticalEventEngineFenceTest`, `DynamoEpisodeStoreTest`

Interfaces invented while wiring the engine (not in the T2.2 contract above).

T4.1a:

```java
// FenceRuleBounds
public static final List<String> RULE_TYPES;          // enter, exit, dwell, speed, arrival
public boolean holdsAllRuleTypes();                    // the engine evaluates fences only when true
/** family: geofence rows with fence_rule S; param_bounds M {param: {min N, max N}}; enabled is ignored. */
public static FenceRuleBounds fromCatalogRows(List<Map<String, AttributeValue>> rows);
// FenceSource
public FenceRuleBounds bounds();                       // the bounds of the last load
// KnownPlaceLookup
public String fleetOf(String vehicleId) throws FleetUnknownException; // vehicle row fleetId, cached; null when none;
                                                       // throws on a failed read with no last-known fleet (g4 W1)
// CriticalEventEngine: 5-arg constructor (fences may be null = no fence or vehicle_moved evaluation)
public CriticalEventEngine(RuleSource, EpisodeStore.Factory, PowertrainLookup.Source, KnownPlaceLookup, FenceSource);
// Episode: 23-arg constructor adding Map<String, Object> attributes (never null; empty for stage 1/2 episodes)
```

T4.1b:

```java
// FenceSource: production factory. Every load scans rulesTable first and rebuilds bounds and catalog from its
// family: geofence rows (seeding after start takes effect within one REFRESH_INTERVAL_MS). A failed rules scan
// keeps the last bounds, catalog and snapshot (staleCount++). The 3-arg constructor keeps fixed bounds and
// FenceCatalog.EMPTY (no fence event or vehicle_moved opens).
public static FenceSource reloadingBounds(String tableName, TableScanner scanner, String rulesTable);
// F68.2: the first load is synchronous (open(), or the first current()); later due loads run on an executor
// (production: one daemon thread RELOAD_THREAD_NAME "fence-source-reload", created lazily), one in flight, results
// published as one immutable holder; current() returns the last good snapshot without waiting. After an idle gap
// (no attempt for STALE_LIMIT_MS) the load runs synchronously; a list that keeps failing stays async. Any Throwable
// in a load (VirtualMachineError rethrown) counts staleCount and frees the slot. Tests pass an Executor
// (FenceSource.DirectExecutor.INSTANCE keeps loads synchronous).
public static FenceSource reloadingBounds(String tableName, TableScanner scanner, String rulesTable, Executor executor);
public FenceSource(String tableName, TableScanner scanner, FenceRuleBounds bounds, Executor executor);
public void close();      // idempotent; CriticalEventEngine.close() calls it
public boolean isClosed();
public FenceCatalog catalog();
// FenceCatalog (new): per event_id of family: geofence rows
public static FenceCatalog fromCatalogRows(List<Map<String, AttributeValue>> rows);
public Row row(String eventId);                        // null when absent
public boolean enabled(String eventId);                // row present and enabled BOOL true (call 52 kill switch)
public static final class Row { eventId; enabled; severity; delivery; addressee; }
// EpisodeStore.Marker: 10-arg constructor adding Map<String, Object> attributes (read back by openMarkers)
// CriticalEventEngine getters: geofenceRulesRefused(), fenceSourceStale(), geofenceColdStartUnknown(),
//   geofenceExcessFences(); static registerGeofenceMetrics(MetricGroup)
```

Item attributes (`DynamoEpisodeStore`): an episode with non-empty `attributes` (fence events and vehicle_moved)
gets each as a top-level attribute on both the episode and the marker item (String S, Number N, Boolean BOOL,
Map M, List L), plus `eventId` and `geofenceId` from `FenceKeys.attributes(subject)`. Existing attribute names
are never overwritten. Episodes with empty attributes (every stage 1/2 event) write exactly the stage 2 items
(`open_nonFenceEpisode_itemKeysUnchanged`). Rehydration prefers the marker's `geofenceId` / `eventId` /
`fenceVersion` attributes and parses the subject for markers without them.

Episode attributes written by the engine: every fence episode `family: geofence`, `delivery`, `addressee`,
`severity` (from its catalog row), `geofenceId`, `fenceName`, `fenceVersion`, `activeHours` (gated rules); speeding
adds `limitKph` (the fence rule's `limit_kph`), `speedUnit` (the car's signal 66 unit), `peakSpeedKph`; dwell
adds `minutes` (integer, the fence rule's dwell `minutes`; D8 "for over {minutes} min"), and no other event carries it.
vehicle_moved gets `family`, `delivery`, `severity`, its evidence and a resolved `addressee` (T4.1c, D8/F15):
`FleetTypeLookup.resolve(vehicleId)` reads the vehicles row's `attributes.fleetType` (GetItem, projection
`attributes.fleetType`, cached per car 10 min, failed reads 1 min, 50 000 cars): exactly `oem-owner` (no trim, no case folding) → `owner`, any other
value → `fleet`, missing/error/no lookup → `fleet` and `GeofenceAddresseeUnresolved` +1. `owner_or_fleet` is never
written on an episode. Engine constructor: `(rules, stores, powertrains, knownPlaces, fences, fleetTypes)`.

Gate (call 52): a fence OPEN or vehicle_moved OPEN is dropped when its catalog row is not `enabled: true`. Bounds
load from disabled rows, so a disabled `enter` does not refuse the fence's `enter` rule. A dropped OPEN leaves
`fence-state` marking the event open until the side changes (enabling mid-episode opens on the next crossing).

Metrics (`kinesisanalytics`): `GeofenceRulesRefused` (snapshot `refusedRuleCount`, once per load),
`FenceSourceStale` (delta of `staleCount() + overCapCount()`), `GeofenceColdStartUnknown` (a fence's side goes
from unknown/absent to known on a record that opens no episode for it; also counts a fence first seen by a car
after start), `GeofenceExcessFences` (a fence becoming over the 50 cap for a car, once), T4.1a's
`GeofenceFutureReadingsSkipped`, `GeofenceFleetUnknown` (a record whose fleet read failed with no last-known fleet:
fence evaluation is skipped, `fence-state` untouched and no fence episode opened or closed, while `vehicle_moved`
still runs; review g4 W1 and cycle 2) and
`GeofenceEvaluationFailed` (an unchecked exception in geofencing; the record's stage 1/2 rules still run; g4 S6).

Coverage (written on change only, keyed state `fence-coverage` `MapState<String subject, String "STATE|reason">`;
no entry = RUNNABLE, so a healthy car writes nothing):

| Item `eventId` | State | `reason` | When |
|---|---|---|---|
| each of the 5 fence event ids | NOT_RECEIVED | `fence list not loaded` | `FenceSource.status == NOT_RECEIVED` |
| each of the 5 fence event ids | NOT_RECEIVED | `fence rule bounds not loaded` | loaded, but bounds lack a rule type |
| `<eventId>@<gf>` per rule of an excess fence | NOT_APPLICABLE | `more than 50 fences` | `Lookup.notApplicable` |
| `<eventId>@<gf>` per refused rule | NOT_APPLICABLE | the `FenceRefusal` reason | rule refused at load (fence still loaded) |
| `critical_event.geofence_speed@<gf>` | NOT_APPLICABLE | `speed unit '<u>' not supported` | `FenceAction.NOT_APPLICABLE` |

Recovery writes RUNNABLE once (speed-unit entries stay until the unit changes). A fence refused whole has no row,
so it can't be mapped to a car: metric only. Form key of each item is the D3 rule type.

Mutants (T4.1b, `git archive` copy): drop the enabled gate → `disabledEnterRowOpensNoEnterButExitStillOpens`
fails; drop `putGeofenceAttributes` → `open_fenceEpisode_writesAttributesOnEpisodeAndMarker` and
`openMarkers_readsFenceAttributesBack` fail; rules table read on the first load only →
`catalogRowsSeededAfterStartTakeEffectWithinOneScan` fails. All caught.
