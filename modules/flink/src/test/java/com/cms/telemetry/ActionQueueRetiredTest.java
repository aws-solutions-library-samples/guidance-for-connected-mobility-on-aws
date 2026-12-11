package com.cms.telemetry;

import org.junit.Test;

import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.List;
import java.util.stream.Collectors;
import java.util.stream.Stream;

import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

/**
 * CMS issue 2026-10-05-flink-vfo-action-queue-writer-removed: the VFO action queue is retired and
 * nothing reads it. No Flink processor may write it again, so no main source names the table.
 * The behaviour tests (ddb.actions stays empty on CRITICAL raises) cover the shipped writer paths;
 * this one catches a new writer added under another method name.
 */
public class ActionQueueRetiredTest {
    @Test
    public void noProcessorNamesTheActionQueueTable() throws Exception {
        Path dir = Paths.get("src/main/java/com/cms/telemetry");
        assertTrue("source dir found from the module root", Files.isDirectory(dir));
        List<Path> sources;
        try (Stream<Path> files = Files.walk(dir)) {
            sources = files.filter(f -> f.toString().endsWith(".java")).collect(Collectors.toList());
        }
        assertTrue("checked the processors, not an empty tree", sources.size() > 10);
        for (Path f : sources) {
            String src = new String(Files.readAllBytes(f), StandardCharsets.UTF_8);
            assertFalse(f + " names the retired vfo-action-queue table", src.contains("vfo-action-queue"));
            assertFalse(f + " still has emitDtcPendingAction", src.contains("emitDtcPendingAction"));
        }
    }
}
