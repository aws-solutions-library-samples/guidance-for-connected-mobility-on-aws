-- warranty_coverage — Athena DDL (task 2.2)
-- ===========================================
-- View: adp_${stage}_fleet_recall.warranty_coverage
-- One row per (vin, coverage_group) for every managed VIN and every coverage group.
--
-- Source tables (interface.md § 9):
--   adp_${stage}_fleet_recall.managed_vehicles   — managed VINs + fleet_id (newest snapshot)
--   adp_${stage}_dimensions.vins                 — in_service_date
--   adp_${stage}_fleet_ops.daily_usage           — miles_driven per day (Stage B view)
--   dms_staging.warranty_terms                   — coverage groups, term_years, term_miles
--   adp_${stage}_fleet_recall.parameters         — coverage_horizon_days
--
-- managed_vehicles source (F2.A1 / call 37(d)):
--   Reads the newest daily snapshot: MAX(snapshot_date) in the job-written Iceberg table.
--   The FleetRecallStack job refreshes this table daily; consumers read here only.
--
-- Terms read rule (decisions.md call 1 / fleet-warranty.md § 7.2 / interface.md § 5):
--   Filter warranty_terms to rows where effective_from <= CURRENT_DATE.
--   Among those rows, use the SINGLE NEWEST terms_version (semver comparison, NOT
--   lexicographic). Semver: compare major/minor/patch as integers via SPLIT_PART so
--   that '1.10.0' > '1.9.0' (lexicographic would reverse this).
--   All three coverage groups share the same version.
--
-- A VIN with in_service_date > CURRENT_DATE gets one row per coverage_group with
-- not_in_service = TRUE and all coverage columns NULL.
--
-- miles_to_date: sum of daily_usage.miles_driven from in_service_date through
--   CURRENT_DATE - 1 day (yesterday).
--
-- expires_within_30d (call 21): TRUE only when coverage is NOT yet expired on EITHER
--   term (ends_on >= CURRENT_DATE AND miles_left >= 0) AND (expires by date within
--   coverage_horizon_days OR expires by projected miles within coverage_horizon_days).
--   Already-expired coverage does NOT set this flag.
--
-- No copy of terms in ADP (spec D2, D4): all term values read directly from
-- dms_staging.warranty_terms.
--
-- Portable Athena engine v3 (Trino) SQL.
--
-- Usage: python3 recall_campaigns/apply_ddl.py --stage staging

CREATE OR REPLACE VIEW adp_${stage}_fleet_recall.warranty_coverage AS
WITH

-- Newest snapshot date from the daily job (F2.A1 / call 37(d)).
-- The FleetRecallStack job retains up to 7 days of snapshots; MAX selects the newest.
newest_snapshot AS (
    SELECT MAX(snapshot_date) AS snapshot_date
    FROM adp_${stage}_fleet_recall.managed_vehicles
),

-- Managed VINs (newest snapshot only)
managed AS (
    SELECT mv.vin, mv.fleet_id
    FROM adp_${stage}_fleet_recall.managed_vehicles mv
    JOIN newest_snapshot ns ON mv.snapshot_date = ns.snapshot_date
),

-- In-service date from the VIN dimension
dims AS (
    SELECT vin, in_service_date
    FROM adp_${stage}_dimensions.vins
),

-- Parameters (coverage horizon)
params AS (
    SELECT coverage_horizon_days
    FROM adp_${stage}_fleet_recall.parameters
),

-- Terms read rule (call 1 / interface.md § 5):
-- Step 1: rows whose effective_from is on or before today.
effective_terms AS (
    SELECT *
    FROM dms_staging.warranty_terms
    WHERE effective_from <= CURRENT_DATE
),

-- Step 2: select the single newest terms_version using semver (numeric) comparison.
-- SPLIT_PART is supported in both Trino and DuckDB; it uses 1-based position.
-- Ordering by (major DESC, minor DESC, patch DESC) gives the highest semver first.
-- LIMIT 1 picks exactly one version so all three coverage groups share it.
-- S4: reject versions that do not parse as x.y.z integers (would yield NULL sort keys,
-- sorting FIRST under DESC and silently being selected as the "newest" version).
-- A row that fails CAST(... AS INT) on any part is excluded here rather than silently
-- promoted; such a row should be corrected in dms_staging.warranty_terms.
latest_version AS (
    SELECT terms_version
    FROM effective_terms
    WHERE TRY_CAST(SPLIT_PART(terms_version, '.', 1) AS INT) IS NOT NULL
      AND TRY_CAST(SPLIT_PART(terms_version, '.', 2) AS INT) IS NOT NULL
      AND TRY_CAST(SPLIT_PART(terms_version, '.', 3) AS INT) IS NOT NULL
    ORDER BY
        CAST(SPLIT_PART(terms_version, '.', 1) AS INT) DESC,
        CAST(SPLIT_PART(terms_version, '.', 2) AS INT) DESC,
        CAST(SPLIT_PART(terms_version, '.', 3) AS INT) DESC
    LIMIT 1
),

-- Step 3: all rows belonging to the selected version (one per coverage_group).
current_terms AS (
    SELECT et.coverage_group, et.term_years, et.term_miles
    FROM effective_terms et
    JOIN latest_version lv ON et.terms_version = lv.terms_version
),

-- Daily usage aggregates per VIN.
-- miles_to_date: cumulative from in_service_date through CURRENT_DATE - 1 (yesterday).
-- daily_avg_miles_30d: mean over the 30 calendar days ending yesterday (>= today-30).
--   Days with no usage row are not counted (only days present in the table average).
--   The view is adp_${stage}_fleet_ops.daily_usage (Stage B); its date column is
--   named usage_date (daily_usage.sql: usage_date from energy_usage.usage_date).
usage_agg AS (
    SELECT
        m.vin,
        COALESCE(
            SUM(
                CASE
                    WHEN du.usage_date >= d.in_service_date
                     AND du.usage_date <= CURRENT_DATE - INTERVAL '1' DAY
                    THEN du.miles_driven
                    ELSE 0
                END
            ),
            0
        )                                                      AS miles_to_date,
        AVG(
            CASE
                WHEN du.usage_date >= CURRENT_DATE - INTERVAL '30' DAY
                 AND du.usage_date <= CURRENT_DATE - INTERVAL '1' DAY
                THEN du.miles_driven
                ELSE NULL
            END
        )                                                      AS daily_avg_miles_30d
    FROM managed m
    JOIN dims d ON d.vin = m.vin
    LEFT JOIN adp_${stage}_fleet_ops.daily_usage du
           ON du.vin = m.vin
    GROUP BY m.vin, d.in_service_date
)

-- Final output: one row per (vin, coverage_group).
-- managed_as_of: the snapshot_date the view read from managed_vehicles (staleness signal).
SELECT
    m.vin,
    m.fleet_id,
    ct.coverage_group,
    d.in_service_date,
    ns.snapshot_date                                                     AS managed_as_of,
    CASE WHEN d.in_service_date > CURRENT_DATE THEN TRUE ELSE FALSE END AS not_in_service,
    -- All coverage columns are NULL when not_in_service = TRUE
    CASE WHEN d.in_service_date > CURRENT_DATE THEN NULL
         ELSE CAST(ua.miles_to_date AS BIGINT)
    END                                                                  AS miles_to_date,
    CASE WHEN d.in_service_date > CURRENT_DATE THEN NULL
         ELSE date_add('year', ct.term_years, d.in_service_date)
    END                                                                  AS ends_on,
    CASE WHEN d.in_service_date > CURRENT_DATE THEN NULL
         ELSE CAST(ct.term_miles AS BIGINT)
    END                                                                  AS miles_limit,
    CASE WHEN d.in_service_date > CURRENT_DATE THEN NULL
         ELSE CAST(ct.term_miles AS BIGINT) - CAST(ua.miles_to_date AS BIGINT)
    END                                                                  AS miles_left,
    CASE WHEN d.in_service_date > CURRENT_DATE THEN NULL
         ELSE ua.daily_avg_miles_30d
    END                                                                  AS daily_avg_miles_30d,
    -- expires_within_30d (call 21 / interface.md § 5):
    -- Only TRUE for coverage not yet expired on EITHER term (ends_on >= today AND miles_left >= 0).
    -- Already-expired coverage → FALSE, never TRUE.
    CASE
        WHEN d.in_service_date > CURRENT_DATE THEN NULL
        -- Check: already expired on date term or miles term?
        WHEN date_add('year', ct.term_years, d.in_service_date) < CURRENT_DATE
             OR (CAST(ct.term_miles AS BIGINT) - CAST(ua.miles_to_date AS BIGINT)) < 0
             THEN FALSE
        -- Expiry by date: ends_on <= CURRENT_DATE + coverage_horizon_days
        WHEN date_add('year', ct.term_years, d.in_service_date)
             <= date_add('day', p.coverage_horizon_days, CURRENT_DATE)
             THEN TRUE
        -- Expiry by miles: miles_left < daily_avg * coverage_horizon_days
        WHEN ua.daily_avg_miles_30d IS NOT NULL
         AND (CAST(ct.term_miles AS BIGINT) - CAST(ua.miles_to_date AS BIGINT))
             < (ua.daily_avg_miles_30d * CAST(p.coverage_horizon_days AS DOUBLE))
             THEN TRUE
        ELSE FALSE
    END                                                                  AS expires_within_30d
FROM managed m
CROSS JOIN newest_snapshot ns
JOIN dims d ON d.vin = m.vin
CROSS JOIN current_terms ct
CROSS JOIN params p
LEFT JOIN usage_agg ua ON ua.vin = m.vin
