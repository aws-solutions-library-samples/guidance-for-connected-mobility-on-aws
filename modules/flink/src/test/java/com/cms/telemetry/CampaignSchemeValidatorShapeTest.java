package com.cms.telemetry;

import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.util.*;

import static org.junit.Assert.*;

/** DynamoDB-only shapes the JSON vectors can't express (review cycle 3, Suggestion 3). */
public class CampaignSchemeValidatorShapeTest {

    private static Map<String, AttributeValue> row(AttributeValue signals) {
        Map<String, AttributeValue> cs = new HashMap<>();
        cs.put("type", AttributeValue.fromS("TIME_BASED"));
        cs.put("periodMs", AttributeValue.fromN("30000"));
        Map<String, AttributeValue> r = new HashMap<>();
        r.put("collectionScheme", AttributeValue.fromM(cs));
        r.put("signalsToCollect", signals);
        return r;
    }

    @Test
    public void numberSetSignalsAreRefusedAsNotAList() {
        CampaignSchemeValidator.ValidationResult r =
                CampaignSchemeValidator.validate(row(AttributeValue.fromNs(List.of("1", "2"))), Set.of(1, 2));
        assertEquals(List.of(CampaignSchemeValidator.SIGNAL_NOT_INTEGER), r.errorCodes);
    }

    @Test
    public void stringSetSignalsAreRefusedAsNotAList() {
        CampaignSchemeValidator.ValidationResult r =
                CampaignSchemeValidator.validate(row(AttributeValue.fromSs(List.of("1"))), Set.of(1));
        assertEquals(List.of(CampaignSchemeValidator.SIGNAL_NOT_INTEGER), r.errorCodes);
    }

    @Test
    public void messagesEscapeControlCharactersAndAreBounded() {
        Map<String, AttributeValue> cs = new HashMap<>();
        cs.put("type", AttributeValue.fromS("CONDITION_BASED"));
        cs.put("conditionExpression", AttributeValue.fromS("evil\n[ERROR] forged line " + "x".repeat(1000)));
        Map<String, AttributeValue> r = new HashMap<>();
        r.put("collectionScheme", AttributeValue.fromM(cs));
        r.put("signalsToCollect", AttributeValue.fromL(List.of(AttributeValue.fromN("40"))));
        CampaignSchemeValidator.ValidationResult v = CampaignSchemeValidator.validate(r, Set.of(40));
        assertFalse(v.isOk());
        for (String m : v.errorMessages) {
            assertFalse(m, m.contains("\n"));
            assertTrue(m.length() <= 300);
        }
        assertTrue(String.join("|", v.errorMessages).contains("\\u000a"));
    }
}
