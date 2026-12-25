// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import static org.junit.Assert.assertNotNull;

import java.util.List;
import java.util.Map;

import org.apache.flink.api.common.ExecutionConfig;
import org.apache.flink.api.java.ClosureCleaner;
import org.apache.flink.util.InstantiationUtil;
import org.junit.Test;

import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

/**
 * Flink-side serializability contract for {@link EventRuleSource}.
 *
 * <p>Before this test shipped, {@link EventRuleSource} held its {@code clock} in a plain {@link
 * java.util.function.LongSupplier} field and defaulted it to {@code System::currentTimeMillis}. The reference compiles
 * to an unserialisable synthetic lambda, so {@code CriticalEventEngineJob}'s {@code .process(new
 * CriticalEventEngine(ruleSource, ...))} failed inside {@link ClosureCleaner#clean} with
 * {@code java.io.NotSerializableException: com.cms.telemetry.criticalevents.EventRuleSource$$Lambda$...} and the
 * Managed Flink application went STARTING → READY with {@code CodeError.InvalidApplicationCode}. All existing
 * {@link EventRuleSourceTest} cases instantiated the class but never put it through Flink's serializer, so the
 * defect was invisible until staging deploy (issue 2026-12-10-ce-engine-lambda-not-serializable).
 *
 * <p>Mutation: changing {@code clock} back to {@code LongSupplier} and dropping the
 * {@code (SerializableLongSupplier) System::currentTimeMillis} cast must break this test.
 */
public class EventRuleSourceFlinkSerializableTest {

    private static final class EmptyScanner implements EventRuleSource.TableScanner {
        private static final long serialVersionUID = 1L;

        @Override
        public List<Map<String, AttributeValue>> scanAll(String tableName) {
            return List.of();
        }
    }

    /** The production constructor — the one {@link CriticalEventEngineJob#run} calls. */
    private static EventRuleSource productionRuleSource() {
        return new EventRuleSource("cms-staging-critical-event-rules",
                "cms-staging-signal-catalog", new EmptyScanner());
    }

    @Test
    public void ruleSourceRoundTrips() throws Exception {
        byte[] bytes = InstantiationUtil.serializeObject(productionRuleSource());
        EventRuleSource back = InstantiationUtil.deserializeObject(bytes, getClass().getClassLoader());
        assertNotNull(back);
    }

    @Test
    public void engineCapturingTheRuleSourcePassesClosureCleaner() {
        // DataStream.process → clean(...) → ClosureCleaner.clean(fn, RECURSIVE, true): the call that threw
        // "NotSerializableException: EventRuleSource$$Lambda$1104" on the 2026-12-10 13:38Z staging deploy.
        CriticalEventEngine engine = new CriticalEventEngine(
                productionRuleSource(),
                /* stores */ (EpisodeStore.Factory) () -> { throw new UnsupportedOperationException("not used in serializer"); },
                /* fuelTypes */ (CriticalEventEngine.FuelTypeLookup) vehicleId -> null);
        ClosureCleaner.clean(engine, ExecutionConfig.ClosureCleanerLevel.RECURSIVE, true);
    }

    @Test
    public void engineCapturingTheRuleSourceRoundTrips() throws Exception {
        CriticalEventEngine engine = new CriticalEventEngine(
                productionRuleSource(),
                (EpisodeStore.Factory) () -> { throw new UnsupportedOperationException("not used in serializer"); },
                (CriticalEventEngine.FuelTypeLookup) vehicleId -> null);
        byte[] bytes = InstantiationUtil.serializeObject(engine);
        CriticalEventEngine back = InstantiationUtil.deserializeObject(bytes, getClass().getClassLoader());
        assertNotNull(back);
    }
}
