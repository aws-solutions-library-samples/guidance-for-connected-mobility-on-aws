// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import org.junit.Test;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.ArrayList;
import java.util.List;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import java.util.stream.Stream;

import static org.junit.Assert.assertTrue;

/**
 * Prompt 449 (issue 2026-12-19-critical-engine-rocksdb-ttl-null-update): on RocksDB with state TTL, a keyed
 * state's {@code update(null)} throws (the TTL layer wraps the null in a {@code TtlValue} and the value serializer
 * NPEs), which crash-looped the staging engine from the first arrival timer fire. Heap-backend tests can't see it.
 * Every keyed state in the operators uses TTL, so no main source may call {@code update(null)}; use {@code clear()}.
 * {@code CriticalEventEngineArrivalTest}'s RocksDB restore test covers the arrival path at runtime.
 */
public class NoTtlNullUpdateTest {

    private static final Pattern NULL_UPDATE = Pattern.compile("\\.update\\(\\s*null\\s*\\)");

    @Test
    public void noMainSourceCallsUpdateWithNull() throws IOException {
        Path root = Paths.get("src", "main", "java");
        assertTrue("run from modules/flink: " + root.toAbsolutePath(), Files.isDirectory(root));
        List<String> hits = new ArrayList<>();
        try (Stream<Path> files = Files.walk(root)) {
            for (Path f : (Iterable<Path>) files.filter(p -> p.toString().endsWith(".java"))::iterator) {
                List<String> lines = Files.readAllLines(f, StandardCharsets.UTF_8);
                for (int i = 0; i < lines.size(); i++) {
                    Matcher m = NULL_UPDATE.matcher(lines.get(i));
                    if (m.find()) hits.add(root.relativize(f) + ":" + (i + 1));
                }
            }
        }
        assertTrue("keyed state update(null) throws on RocksDB with TTL; use clear(): " + hits, hits.isEmpty());
    }
}
