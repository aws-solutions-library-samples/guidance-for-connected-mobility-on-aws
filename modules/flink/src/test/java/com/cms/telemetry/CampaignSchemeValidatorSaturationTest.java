package com.cms.telemetry;

import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.util.*;

import static org.junit.Assert.*;

/**
 * A huge integral N must not wrap into a valid range (BigDecimal.longValue() keeps only the low 64 bits:
 * 18446744073709552616 would read as 1000). Architect, review of FG1.2.
 */
public class CampaignSchemeValidatorSaturationTest {

    private static Map<String, AttributeValue> row(String periodN) {
        Map<String, AttributeValue> cs = new HashMap<>();
        cs.put("type", AttributeValue.fromS("TIME_BASED"));
        cs.put("periodMs", AttributeValue.fromN(periodN));
        Map<String, AttributeValue> r = new HashMap<>();
        r.put("collectionScheme", AttributeValue.fromM(cs));
        r.put("signalsToCollect", AttributeValue.fromL(List.of(AttributeValue.fromN("1"))));
        return r;
    }

    @Test
    public void periodThatWrapsTo1000IsRefused() {
        // 2^64 + 1000: low 64 bits are 1000
        CampaignSchemeValidator.ValidationResult r =
                CampaignSchemeValidator.validate(row("18446744073709552616"), Set.of(1));
        assertFalse(r.isOk());
        assertTrue(r.errorCodes.toString(), r.errorCodes.contains(CampaignSchemeValidator.PERIOD_RANGE));
    }

    @Test
    public void normalPeriodStillOk() {
        assertTrue(CampaignSchemeValidator.validate(row("30000"), Set.of(1)).isOk());
    }

    @Test
    public void saturation() {
        assertEquals(Long.MAX_VALUE, CampaignSchemeValidator.toLongSaturating("18446744073709552616"));
        assertEquals(Long.MIN_VALUE, CampaignSchemeValidator.toLongSaturating("-18446744073709552616"));
        assertEquals(30000L, CampaignSchemeValidator.toLongSaturating("30000.0"));
    }
}
