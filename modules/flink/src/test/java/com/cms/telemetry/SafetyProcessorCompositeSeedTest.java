package com.cms.telemetry;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.apache.flink.util.Collector;
import org.junit.Assume;
import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.nio.charset.StandardCharsets;
import java.util.*;
import java.util.concurrent.TimeUnit;

import static org.junit.Assert.*;

/**
 * The seed's composite safety rows, run through SafetyProcessor's own catalog loader and rule
 * evaluation (review g3d3a cycle 1 W1).
 *
 * {@code evaluateRule} returns false unless one of the rule's top-level {@code json_fields} is in
 * the record, before it reads {@code composite_condition}. Composite rows seeded without top-level
 * fields (drowsy_driving, tailgating, unsafe_lane_change, seatbelt_unfastened) could never fire.
 *
 * The rows are read from {@code deployment/scripts/seed_event_catalog.py} itself: a python3 stdlib
 * snippet parses the file's {@code EVENTS}/{@code OEM1_EVENTS} literals (no boto3 import) and prints
 * them as DynamoDB wire JSON, which a fake client returns from the event-catalog scan.
 *
 * Mutant: drop tailgating's top-level json_fields in the seed -> tailgatingFires... fails.
 * Rows in {@code deployment/scripts/_lib/event_gate_holds.py} GATE_HELD_CLOSED are seeded without top-level fields
 * and must never fire (security review g3d3a cycle 1 W); {@code heldClosedRowsNeverFire} pins that.
 */
public class SafetyProcessorCompositeSeedTest {

    private static final String SIGNAL_TABLE = "t-signal";
    private static final String EVENT_TABLE = "t-catalog";

    /**
     * Parses the seed with ast (no import, so no boto3 session) and prints {"rows": its safety composite rows as wire
     * JSON, "held": the GATE_HELD_CLOSED ids from _lib/event_gate_holds.py (literal_eval)}. The EVENTS literals are
     * evaluated with no builtins and only Decimal in scope (security review g3d3a cycle 1 S2a).
     */
    private static final String DUMP_SEED = String.join("\n",
            "import ast, json, sys",
            "from decimal import Decimal",
            "tree = ast.parse(open(sys.argv[1], encoding='utf-8').read())",
            "rows = []",
            "for node in tree.body:",
            "    if isinstance(node, ast.Assign) and any(getattr(t, 'id', None) in ('EVENTS', 'OEM1_EVENTS') for t in node.targets):",
            "        rows += eval(compile(ast.Expression(node.value), 'seed', 'eval'), {'__builtins__': {}, 'Decimal': Decimal})",
            "held = []",
            "for node in ast.parse(open(sys.argv[2], encoding='utf-8').read()).body:",
            "    if isinstance(node, (ast.Assign, ast.AnnAssign)) and any(getattr(t, 'id', None) == 'GATE_HELD_CLOSED'",
            "            for t in (node.targets if isinstance(node, ast.Assign) else [node.target])):",
            "        held = sorted(ast.literal_eval(node.value))",
            "def wire(v):",
            "    if isinstance(v, bool): return {'BOOL': v}",
            "    if isinstance(v, (Decimal, int, float)): return {'N': str(v)}",
            "    if isinstance(v, str): return {'S': v}",
            "    if isinstance(v, list): return {'L': [wire(x) for x in v]}",
            "    if isinstance(v, dict): return {'M': {k: wire(x) for k, x in v.items()}}",
            "    raise TypeError(type(v))",
            "out = [{k: wire(v) for k, v in r.items()} for r in rows",
            "       if r.get('category') == 'safety' and r.get('condition_type') == 'composite']",
            "print(json.dumps({'rows': out, 'held': held}))");

    private static final long DUMP_TIMEOUT_S = 60;

    private static final Collector<String> NO_OP = new Collector<String>() {
        @Override public void collect(String record) {}
        @Override public void close() {}
    };

    private static class FakeDdb implements DynamoDbClient {
        final List<Map<String, AttributeValue>> eventRows;
        final List<Map<String, AttributeValue>> puts = new ArrayList<>();

        FakeDdb(List<Map<String, AttributeValue>> eventRows) { this.eventRows = eventRows; }

        @Override
        public ScanResponse scan(ScanRequest req) {
            if (EVENT_TABLE.equals(req.tableName())) return ScanResponse.builder().items(eventRows).build();
            return ScanResponse.builder().items(Collections.emptyList()).build();
        }

        @Override
        public PutItemResponse putItem(PutItemRequest req) {
            puts.add(new HashMap<>(req.item()));
            return PutItemResponse.builder().build();
        }

        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }

    private List<Map<String, AttributeValue>> seedRows;
    private Set<String> heldIds;
    private FakeDdb ddb;
    private SafetyProcessor.CatalogDrivenSafetyHandler handler;

    @Before
    public void setUp() throws Exception {
        heldIds = new HashSet<>();
        seedRows = loadSeedRows(heldIds);
        ddb = new FakeDdb(seedRows);
        handler = new SafetyProcessor.CatalogDrivenSafetyHandler("t-safety", EVENT_TABLE, SIGNAL_TABLE, "us-west-2");
        inject("ddb", ddb);
        inject("cooldowns", new HashMap<String, Long>());
        inject("schemeToRule", new HashMap<>());
        inject("lastCatalogLoad", System.currentTimeMillis() + 600_000L);
        inject("processedCount", 0L);
        inject("eventsGenerated", 0L);
        Method load = SafetyProcessor.CatalogDrivenSafetyHandler.class.getDeclaredMethod("loadCatalogs");
        load.setAccessible(true);
        inject("rules", load.invoke(handler));
    }

    private void inject(String name, Object value) throws Exception {
        Field f = SafetyProcessor.CatalogDrivenSafetyHandler.class.getDeclaredField(name);
        f.setAccessible(true);
        f.set(handler, value);
    }

    private static List<Map<String, AttributeValue>> loadSeedRows(Set<String> heldOut) throws Exception {
        File scripts = new File(new File("").getAbsoluteFile(), "../../deployment/scripts");
        File seed = new File(scripts, "seed_event_catalog.py");
        File holds = new File(scripts, "_lib/event_gate_holds.py");
        assertTrue("seed not found at " + seed.getCanonicalPath(), seed.isFile());
        assertTrue("holds not found at " + holds.getCanonicalPath(), holds.isFile());
        File outFile = File.createTempFile("seed-dump-", ".json");
        outFile.deleteOnExit();
        Process p;
        try {
            p = new ProcessBuilder("python3", "-c", DUMP_SEED, seed.getCanonicalPath(), holds.getCanonicalPath())
                    .redirectErrorStream(true).redirectOutput(outFile).start();
        } catch (IOException e) {
            Assume.assumeNoException("python3 not on PATH", e);
            throw e;
        }
        // Bounded (security review g3d3a cycle 1 S2b): output goes to a file, so a full pipe cannot block the wait.
        if (!p.waitFor(DUMP_TIMEOUT_S, TimeUnit.SECONDS)) {
            p.destroyForcibly();
            fail("seed dump did not finish within " + DUMP_TIMEOUT_S + " s");
        }
        String out;
        try (InputStream in = new FileInputStream(outFile)) {
            out = readAll(in);
        } finally {
            outFile.delete();
        }
        assertEquals("seed dump failed: " + out, 0, p.exitValue());
        JsonNode doc = new ObjectMapper().readTree(out);
        for (JsonNode id : doc.get("held")) heldOut.add(id.asText());
        List<Map<String, AttributeValue>> rows = new ArrayList<>();
        for (JsonNode row : doc.get("rows")) {
            Map<String, AttributeValue> item = new HashMap<>();
            row.fields().forEachRemaining(e -> item.put(e.getKey(), toAttr(e.getValue())));
            rows.add(item);
        }
        return rows;
    }

    private static String readAll(InputStream in) throws IOException {
        ByteArrayOutputStream buf = new ByteArrayOutputStream();
        byte[] chunk = new byte[8192];
        int n;
        while ((n = in.read(chunk)) > 0) buf.write(chunk, 0, n);
        return buf.toString(StandardCharsets.UTF_8.name());
    }

    private static AttributeValue toAttr(JsonNode wire) {
        if (wire.has("S")) return AttributeValue.builder().s(wire.get("S").asText()).build();
        if (wire.has("N")) return AttributeValue.builder().n(wire.get("N").asText()).build();
        if (wire.has("BOOL")) return AttributeValue.builder().bool(wire.get("BOOL").asBoolean()).build();
        if (wire.has("L")) {
            List<AttributeValue> l = new ArrayList<>();
            for (JsonNode x : wire.get("L")) l.add(toAttr(x));
            return AttributeValue.builder().l(l).build();
        }
        Map<String, AttributeValue> m = new HashMap<>();
        wire.get("M").fields().forEachRemaining(e -> m.put(e.getKey(), toAttr(e.getValue())));
        return AttributeValue.builder().m(m).build();
    }

    private List<String> firedFor(String record) {
        int before = ddb.puts.size();
        handler.flatMap(record, NO_OP);
        List<String> fired = new ArrayList<>();
        for (Map<String, AttributeValue> put : ddb.puts.subList(before, ddb.puts.size())) {
            fired.add(put.get("event_id").s());
        }
        return fired;
    }

    private static String record(String vehicleId, String fields) {
        return "{\"vehicleId\":\"" + vehicleId + "\",\"timestamp\":1000000," + fields + "}";
    }

    @Test
    public void theSeedHasTheCompositeSafetyRows() {
        Set<String> ids = new HashSet<>();
        for (Map<String, AttributeValue> r : seedRows) ids.add(r.get("event_id").s());
        assertTrue(ids.toString(), ids.containsAll(Arrays.asList(
                "safety.drowsy_driving", "safety.tailgating", "safety.unsafe_lane_change", "safety.seatbelt_unfastened")));
    }

    /**
     * VSS 6.1 3D.4: the seed's tailgating row is in 6.1 units, speed km/h (66) and the time gap in ms (1406), so the
     * records are too. 40 mph = 64.37 km/h, 25 mph = 40.23 km/h; the 30 mph floor is 48.28-48.29 km/h, so no case
     * sits near it. Mutant: a record back in mph/s (speed 40, gap 1.0) -> the one-second case does not fire.
     */
    @Test
    public void tailgatingFiresOnAOneSecondGapAt40Mph() {
        assertEquals(Collections.singletonList("safety.tailgating"),
                firedFor(record("V-TG-1", "\"speed\":64.37,\"following_distance\":1000")));
    }

    @Test
    public void tailgatingDoesNotFireOnATwoAndAHalfSecondGap() {
        assertEquals(Collections.emptyList(),
                firedFor(record("V-TG-2", "\"speed\":64.37,\"following_distance\":2500")));
    }

    @Test
    public void tailgatingDoesNotFireBelow30Mph() {
        assertEquals(Collections.emptyList(),
                firedFor(record("V-TG-3", "\"speed\":40.23,\"following_distance\":1000")));
    }

    /** A record meeting each of the row's conditions on the condition's first field. */
    private static String meetingAllConditions(Map<String, AttributeValue> row) {
        StringBuilder fields = new StringBuilder();
        for (AttributeValue cond : row.get("composite_condition").m().get("conditions").l()) {
            Map<String, AttributeValue> c = cond.m();
            String field = c.get("json_fields").l().get(0).s();
            double v = Double.parseDouble(c.get("value").n());
            String op = c.containsKey("operator") ? c.get("operator").s() : ">";
            double x = (">".equals(op) || "abs>".equals(op)) ? v + 1 : "<".equals(op) ? v - 0.5 : v;
            if (fields.length() > 0) fields.append(',');
            fields.append('"').append(field).append("\":").append(x);
        }
        return fields.toString();
    }

    /** Every armed composite safety row fires when its conditions hold; GATE_HELD_CLOSED rows are skipped. */
    @Test
    public void everyCompositeSafetyRowFiresWhenItsConditionsHold() {
        int n = 0;
        for (Map<String, AttributeValue> row : seedRows) {
            String eventId = row.get("event_id").s();
            if (heldIds.contains(eventId)) continue;
            String fields = meetingAllConditions(row);
            List<String> fired = firedFor(record("V-ALL-" + (n++), fields));
            assertTrue(eventId + " did not fire on " + fields + " (fired " + fired + ")", fired.contains(eventId));
        }
        assertTrue("no composite rows exercised", n >= 2);
    }

    /**
     * 3D.4 U4c: {@code abs>} is |x| > v. Mutant: {@code abs>} implemented as plain {@code >} -> the negative cases fail.
     */
    @Test
    public void absGreaterComparesTheMagnitude() {
        assertTrue(SafetyProcessor.CatalogDrivenSafetyHandler.evalOp(3.5, "abs>", 3));
        assertTrue(SafetyProcessor.CatalogDrivenSafetyHandler.evalOp(-3.5, "abs>", 3));
        assertFalse(SafetyProcessor.CatalogDrivenSafetyHandler.evalOp(2.9, "abs>", 3));
        assertFalse(SafetyProcessor.CatalogDrivenSafetyHandler.evalOp(-2.9, "abs>", 3));
        assertFalse(SafetyProcessor.CatalogDrivenSafetyHandler.evalOp(-3.5, ">", 3));
        assertFalse(SafetyProcessor.CatalogDrivenSafetyHandler.evalOp(3.5, "abs<", 3));
    }

    /** The FWE record as FWTelemetryProcessor names its fields: lateralG (127, m/s^2, signed), turn_signal, speed km/h. */
    private static String laneChange(String vehicleId, double lateralG, int turnSignal) {
        return record(vehicleId, "\"lateralG\":" + lateralG + ",\"turn_signal\":" + turnSignal + ",\"speed\":80.0");
    }

    /**
     * 3D.4 U4c: the seeded unsafe_lane_change row fires on a lane change in either direction, without a signal, above
     * 40 mph. Mutant: the seed's lateral operator back to {@code >} -> the right-hand (negative) case fails.
     */
    @Test
    public void unsafeLaneChangeFiresOnARightHandLaneChange() {
        assertEquals(Collections.singletonList("safety.unsafe_lane_change"), firedFor(laneChange("V-ULC-R", -3.5, 0)));
    }

    @Test
    public void unsafeLaneChangeFiresOnALeftHandLaneChange() {
        assertEquals(Collections.singletonList("safety.unsafe_lane_change"), firedFor(laneChange("V-ULC-L", 3.5, 0)));
    }

    @Test
    public void unsafeLaneChangeDoesNotFireOnAnOrdinaryLaneChange() {
        assertEquals(Collections.emptyList(), firedFor(laneChange("V-ULC-OR", -2.9, 0)));
        assertEquals(Collections.emptyList(), firedFor(laneChange("V-ULC-OL", 2.9, 0)));
        assertEquals(Collections.emptyList(), firedFor(laneChange("V-ULC-S", -3.5, 1)));
    }

    /**
     * p474 item 2 (issues/2026-12-11-seatbelt-violation-polarity): the row reads {@code seatbelt_violation}
     * (1 = unbelted, the MQTT simulator's violation-polarity key) and speed above 5 mph (8.05 km/h). It never reads
     * {@code seatbelt}, which is 1 = FASTENED on MQTT. Mutants: condition[0] reads {@code seatbelt} ->
     * seatbeltUnfastenedNeverReadsTheSeatbeltKey fails; speed condition removed -> the 5 km/h case fires; hold back ->
     * heldClosedRowsNeverFire fails. A top-level {@code seatbelt} alone only widens the presence gate (the composite leg
     * still needs seatbelt_violation), so this suite doesn't catch it; the Python exact-fields test
     * (test_seatbelt_unfastened_never_reads_the_seatbelt_key) does.
     */
    @Test
    public void seatbeltUnfastenedFiresOnAViolationAboveFiveMph() {
        assertEquals(Collections.singletonList("safety.seatbelt_unfastened"),
                firedFor(record("V-SB-1", "\"seatbelt_violation\":1,\"speed\":30")));
    }

    @Test
    public void seatbeltUnfastenedDoesNotFireWithoutAViolation() {
        assertEquals(Collections.emptyList(), firedFor(record("V-SB-2", "\"seatbelt_violation\":0,\"speed\":30")));
    }

    @Test
    public void seatbeltUnfastenedDoesNotFireBelowFiveMph() {
        assertEquals(Collections.emptyList(), firedFor(record("V-SB-3", "\"seatbelt_violation\":1,\"speed\":5")));
    }

    /** {@code seatbelt} has opposite polarity on MQTT (1 = fastened) and FWE, so the row must not read it at all. */
    @Test
    public void seatbeltUnfastenedNeverReadsTheSeatbeltKey() {
        assertEquals(Collections.emptyList(), firedFor(record("V-SB-4", "\"seatbelt\":1,\"speed\":30")));
        assertEquals(Collections.emptyList(), firedFor(record("V-SB-5", "\"seatbelt\":0,\"speed\":30")));
    }

    /**
     * Security review g3d3a cycle 1 W: a GATE_HELD_CLOSED row (drowsy_driving; seatbelt_unfastened until p474 item 2) fires nothing,
     * even on a record meeting all its conditions, because the seed writes it without top-level json_fields.
     * Mutant: drowsy's json_fields back in the seed -> this fails.
     */
    @Test
    public void heldClosedRowsNeverFire() {
        assertTrue(heldIds.toString(), heldIds.contains("safety.drowsy_driving"));
        assertFalse("seatbelt_unfastened is armed since p474 item 2", heldIds.contains("safety.seatbelt_unfastened"));
        int n = 0;
        for (Map<String, AttributeValue> row : seedRows) {
            String eventId = row.get("event_id").s();
            if (!heldIds.contains(eventId)) continue;
            String fields = meetingAllConditions(row);
            List<String> fired = firedFor(record("V-HELD-" + (n++), fields));
            assertEquals(eventId + " is held closed but fired on " + fields, Collections.emptyList(), fired);
        }
        // Held simple rows (safety.collision_detected, prompt 185) are not composite seed rows; the Python suite pins
        // them (test_seed_event_catalog_composite_top_level.test_held_simple_row_loses_its_live_json_fields).
        long heldComposite = seedRows.stream().filter(r -> heldIds.contains(r.get("event_id").s())).count();
        assertTrue("held composite rows: " + heldComposite, heldComposite >= 1);
        assertEquals("held rows exercised", heldComposite, n);
    }
}
