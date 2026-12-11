package com.cms.telemetry.sink;

import org.junit.Test;

import java.lang.reflect.Field;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

/**
 * With {@link CloudWatchLogger#DISABLED_PROPERTY} set (surefire sets it for every unit test), the logger builds no
 * CloudWatch Logs client and buffers nothing, so no test sends CreateLogGroup/PutLogEvents to the account the
 * developer is signed in to (CMS spec 2026-12-01-fwe-every-sample-stored, review-g10-12-cycle3 Warning 2).
 *
 * <p>Mutant: the property check removed from {@code ensureInitialized}. Without a region the client build throws and
 * {@code initialized} stays false; with a region the buffer is created. Either way this test fails.
 */
public class CloudWatchLoggerDisabledTest {

    private static Object field(Object o, String name) throws Exception {
        Field f = CloudWatchLogger.class.getDeclaredField(name);
        f.setAccessible(true);
        return f.get(o);
    }

    @Test
    public void surefire_sets_the_switch() {
        assertEquals("true", System.getProperty(CloudWatchLogger.DISABLED_PROPERTY));
    }

    @Test
    public void disabled_logger_builds_no_client_and_buffers_nothing() throws Exception {
        CloudWatchLogger cw = CloudWatchLogger.forProcessor("CloudWatchLoggerDisabledTest");
        cw.info("one %s", "message");
        cw.warn("two");
        cw.error("three");
        assertTrue("initialized", (Boolean) field(cw, "initialized"));
        assertNull("client", field(cw, "client"));
        assertNull("buffer", field(cw, "buffer"));
    }
}
