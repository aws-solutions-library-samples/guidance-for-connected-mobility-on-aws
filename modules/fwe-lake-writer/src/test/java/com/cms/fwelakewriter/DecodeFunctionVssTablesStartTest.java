package com.cms.fwelakewriter;

import org.apache.flink.configuration.Configuration;
import org.junit.jupiter.api.Test;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.lang.reflect.Constructor;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.net.URL;

import static org.junit.jupiter.api.Assertions.*;

/**
 * Review g3d4a S1: a bad or missing bundled VSS 6.1 table fails {@code DecodeFunction.open()}, so the operator does
 * not start, instead of {@code map()}'s {@code catch (Throwable)} turning every upload into an error row while the job
 * runs and commits offsets.
 *
 * <p>Each case loads {@code com.cms.*} in a child-first class loader that hides one resource, so the table's class
 * init fails there and nowhere else in this JVM. The function is built with a null settings and decoder factory:
 * the tables load before the factory is used.
 *
 * <p>Mutant: {@code loadVssTables()} removed from {@code open()} -> open fails on the null factory
 * (NullPointerException), not the table's init error, and both cases fail.
 */
class DecodeFunctionVssTablesStartTest {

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

    private static Throwable openFailure(String hiddenResource) throws Exception {
        ClassLoader loader = new HidingLoader(DecodeFunctionVssTablesStartTest.class.getClassLoader(), hiddenResource);
        assertNull(loader.getResource(hiddenResource));
        Class<?> settings = Class.forName("com.cms.fwelakewriter.FweSampleLakeWriter$Settings", false, loader);
        Class<?> factory = Class.forName("com.cms.fwelakewriter.FweSampleLakeWriter$DecoderFactory", false, loader);
        Class<?> fn = Class.forName("com.cms.fwelakewriter.FweSampleLakeWriter$DecodeFunction", true, loader);
        Constructor<?> ctor = fn.getDeclaredConstructor(settings, factory);
        ctor.setAccessible(true);
        Object decodeFunction = ctor.newInstance(null, null);
        Method open = fn.getDeclaredMethod("open", Configuration.class);
        open.setAccessible(true);
        InvocationTargetException e = assertThrows(InvocationTargetException.class,
                () -> open.invoke(decodeFunction, new Configuration()));
        return e.getCause();
    }

    private static void assertTableInitFailed(Throwable t, String resource) {
        assertTrue(t instanceof ExceptionInInitializerError, "expected the table's class-init failure, got " + t);
        Throwable cause = t.getCause();
        assertTrue(cause instanceof IllegalStateException && cause.getMessage().contains(resource),
                String.valueOf(cause));
    }

    @Test
    void aMissingConversionTableFailsOpen() throws Exception {
        assertTableInitFailed(openFailure("vss/conversions-6.1.json"), "/vss/conversions-6.1.json");
    }

    @Test
    void aMissingValueMapTableFailsOpen() throws Exception {
        assertTableInitFailed(openFailure("vss/value-maps-6.1.json"), "/vss/value-maps-6.1.json");
    }
}
