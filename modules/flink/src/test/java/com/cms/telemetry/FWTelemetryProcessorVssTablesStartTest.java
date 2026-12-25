package com.cms.telemetry;

import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.net.URL;
import java.util.List;

import static org.junit.Assert.*;

/**
 * Review g3d4a S1: a bad or missing bundled VSS 6.1 table fails the decode at the first record's
 * {@code ensureResolvers}, outside the per-record {@code catch (Throwable)}, instead of every upload being dropped as
 * a decode failure while the job runs.
 *
 * <p>Each case loads {@code com.cms.*} in a child-first class loader that hides one resource, so the table's class
 * init fails there and nowhere else in this JVM.
 *
 * <p>Mutant: {@code loadVssTables()} removed from {@code ensureResolvers} -> the decode catches the init error and
 * returns an empty list, and both cases fail.
 */
public class FWTelemetryProcessorVssTablesStartTest {

    /** Defines {@code com.cms.*} itself from the parent's bytes and hides one resource. */
    static final class HidingLoader extends ClassLoader {
        private final String hidden;

        HidingLoader(ClassLoader parent, String hidden) {
            super(parent);
            this.hidden = hidden;
        }

        @Override
        protected Class<?> loadClass(String name, boolean resolve) throws ClassNotFoundException {
            if (!name.startsWith("com.cms.")) return super.loadClass(name, resolve);
            synchronized (getClassLoadingLock(name)) {
                Class<?> c = findLoadedClass(name);
                if (c == null) {
                    try (InputStream in = getParent().getResourceAsStream(name.replace('.', '/') + ".class")) {
                        if (in == null) throw new ClassNotFoundException(name);
                        ByteArrayOutputStream buf = new ByteArrayOutputStream();
                        byte[] chunk = new byte[8192];
                        int n;
                        while ((n = in.read(chunk)) > 0) buf.write(chunk, 0, n);
                        byte[] b = buf.toByteArray();
                        c = defineClass(name, b, 0, b.length);
                    } catch (IOException e) {
                        throw new ClassNotFoundException(name, e);
                    }
                }
                if (resolve) resolveClass(c);
                return c;
            }
        }

        @Override
        public URL getResource(String name) {
            return hidden.equals(name) ? null : super.getResource(name);
        }
    }

    private static final DynamoDbClient NO_DDB = new DynamoDbClient() {
        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    };

    private static Throwable decodeFailure(String hiddenResource) throws Exception {
        ClassLoader loader = new HidingLoader(FWTelemetryProcessorVssTablesStartTest.class.getClassLoader(), hiddenResource);
        assertNull(loader.getResource(hiddenResource));
        Class<?> proc = Class.forName("com.cms.telemetry.FWTelemetryProcessor", true, loader);
        assertNotSame(FWTelemetryProcessor.class, proc);
        // Another loader's class is another runtime package, so package-private members need setAccessible.
        Method setDdb = proc.getDeclaredMethod("setDdbForTest", DynamoDbClient.class);
        setDdb.setAccessible(true);
        setDdb.invoke(null, NO_DDB);
        Method decode = proc.getDeclaredMethod("decodeFWTelemetry", String.class, String.class, String.class, String.class);
        decode.setAccessible(true);
        try {
            List<?> out = (List<?>) decode.invoke(null, "{\"data\":\"\",\"vehicleId\":\"V-S1\",\"ts\":1}",
                    "t-vehicles", "t-decoder", "us-west-2");
            fail("decode with " + hiddenResource + " hidden returned " + out + " instead of failing the operator");
            return null;
        } catch (InvocationTargetException e) {
            return e.getCause();
        }
    }

    private static void assertTableInitFailed(Throwable t, String resource) {
        assertTrue("expected the table's class-init failure, got " + t, t instanceof ExceptionInInitializerError);
        Throwable cause = t.getCause();
        assertTrue(String.valueOf(cause), cause instanceof IllegalStateException
                && cause.getMessage().contains(resource));
    }

    @Test
    public void aMissingConversionTableFailsTheFirstRecord() throws Exception {
        assertTableInitFailed(decodeFailure("vss/conversions-6.1.json"), "/vss/conversions-6.1.json");
    }

    @Test
    public void aMissingValueMapTableFailsTheFirstRecord() throws Exception {
        assertTableInitFailed(decodeFailure("vss/value-maps-6.1.json"), "/vss/value-maps-6.1.json");
    }
}
