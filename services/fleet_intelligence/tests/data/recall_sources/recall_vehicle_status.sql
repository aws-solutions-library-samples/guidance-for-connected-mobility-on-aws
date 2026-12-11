-- recall_vehicle_status — Athena DDL (task 2.2)
-- ================================================
-- View: adp_${stage}_fleet_recall.recall_vehicle_status
-- One row per (campaign_id, vin) for every managed VIN matching a received campaign.
--
-- Source tables (interface.md § 9):
--   adp_${stage}_fleet_recall.recall_campaigns_received  — date-filtered campaigns
--   adp_${stage}_fleet_recall.parameters                 — signature_lookback_days
--   adp_${stage}_fleet_recall.managed_vehicles           — managed VINs + fleet_id (newest snapshot)
--   adp_${stage}_vehicle_identity.vehicle_identity       — model, model_year, plant, build date
--   adp_${stage}_service_records.service_records         — CONFIRMED signal + ADP remedy
--   dms_staging.repair_orders                            — DMS remedy (latest-image pattern)
--
-- managed_vehicles source (F2.A1 / call 37(d)):
--   Reads the newest daily snapshot: MAX(snapshot_date) in the job-written Iceberg table.
--   The FleetRecallStack job refreshes this table daily; consumers read here only.
--
-- Population rule (interface.md § 3):
--   model IN campaign.models
--   AND model_year BETWEEN model_year_min AND model_year_max
--   AND (plants IS NULL/empty OR assembly_plant IN plants)
--   AND (build_from IS NULL OR manufacture_date >= build_from)
--   AND (build_to   IS NULL OR manufacture_date <= build_to)
--
-- CONFIRMED / POPULATION (interface.md § 3):
--   CONFIRMED when service_records has a dtc_codes entry matching a campaign fault code
--   within COALESCE(campaign.signature_lookback_days, parameters.signature_lookback_days) days.
--   POPULATION otherwise.  A campaign with null/empty fault_codes → always POPULATION.
--
-- Remedied rule — condition a: DMS RO (interface.md § 3, § 7):
--   Latest image by _seq_no DESC (ROW_NUMBER pattern).
--   NEVER filter on record_kind — FI bookings have record_kind = NULL and must be included.
--   Status MUST be in the exact closed list: ('Ready', 'Delivered', 'Invoiced').
--   COMPLETED, Closed and scheduled are explicitly excluded.
--   A recall line in lines JSON must match: pay_type='recall' AND recall_campaign_id=campaign_id.
--   remedied_on = DATE(from_iso8601_timestamp(updated_at))  — call 23; no closed_at in the lake.
--
-- Remedied rule — condition b: ADP service records:
--   service_type='safety_recall' AND linked_campaign_id = campaign_id.
--   remedied_on = service_date.
--
-- Decisions: call 13 (vehicle_vin not vin in DMS), call 23 (remedied_on from updated_at),
--            call 37(d) (managed_vehicles replaces direct read of the managed VIN source).
--
-- Portable Athena engine v3 (Trino) SQL.
--
-- Usage: python3 recall_campaigns/apply_ddl.py --stage staging

CREATE OR REPLACE VIEW adp_${stage}_fleet_recall.recall_vehicle_status AS
WITH

-- Newest snapshot date from the daily job (F2.A1 / call 37(d)).
-- The FleetRecallStack job retains up to 7 days of snapshots (DELETE removes rows
-- older than 7 days); MAX selects the newest one.  On the first day after the table
-- is created only one snapshot exists, but there can be up to 7 afterwards.
newest_snapshot AS (
    SELECT MAX(snapshot_date) AS snapshot_date
    FROM adp_${stage}_fleet_recall.managed_vehicles
),

-- Managed VINs with their fleet assignment (newest snapshot only)
managed AS (
    SELECT mv.vin, mv.fleet_id
    FROM adp_${stage}_fleet_recall.managed_vehicles mv
    JOIN newest_snapshot ns ON mv.snapshot_date = ns.snapshot_date
),

-- Vehicle identity (model, model_year, plant, build date)
vi AS (
    SELECT vin, model, model_year, assembly_plant, manufacture_date
    FROM adp_${stage}_vehicle_identity.vehicle_identity
),

-- Parameters (one row)
params AS (
    SELECT signature_lookback_days
    FROM adp_${stage}_fleet_recall.parameters
),

-- Received campaigns (date-filtered, per interface.md § 2)
received AS (
    SELECT *
    FROM adp_${stage}_fleet_recall.recall_campaigns_received
),

-- Population: managed VINs × received campaigns filtered by the population rule.
-- COALESCE picks the per-campaign lookback when set, else the parameters default.
population AS (
    SELECT
        c.campaign_id,
        m.vin,
        m.fleet_id,
        c.fault_codes,
        COALESCE(c.signature_lookback_days, p.signature_lookback_days) AS lookback_days,
        c.catalog_version
    FROM received c
    CROSS JOIN params p
    JOIN managed m ON TRUE
    JOIN vi ON vi.vin = m.vin
    WHERE vi.model IN (
              SELECT mv FROM UNNEST(c.models) AS t(mv)
          )
      AND vi.model_year BETWEEN c.model_year_min AND c.model_year_max
      AND (
              c.plants IS NULL
           OR CARDINALITY(c.plants) = 0
           OR vi.assembly_plant IN (
                  SELECT pv FROM UNNEST(c.plants) AS t(pv)
              )
          )
      AND (c.build_from IS NULL OR vi.manufacture_date >= c.build_from)
      AND (c.build_to   IS NULL OR vi.manufacture_date <= c.build_to)
),

-- CONFIRMED signal: earliest service record (within lookback window) that carries
-- a fault code present in the campaign's fault_codes list.
-- Service records without dtc_codes, or for campaigns with empty fault_codes,
-- produce no rows here → POPULATION result in the final SELECT.
-- confirming_code and confirming_seen_on come from the SAME record (call 32 / C3):
-- MIN_BY(dtc, service_date) returns the code from the earliest-date record, so
-- both columns are coherent — never a code attributed to a date it was not seen.
confirmed_signals AS (
    SELECT
        pop.campaign_id,
        pop.vin,
        MIN(sr.service_date)               AS confirming_seen_on,
        MIN_BY(dtc, sr.service_date)       AS confirming_code,
        'service_records'                  AS confirming_source
    FROM population pop
    JOIN adp_${stage}_service_records.service_records sr
      ON sr.vin = pop.vin
    CROSS JOIN UNNEST(sr.dtc_codes) AS t(dtc)
    WHERE pop.fault_codes IS NOT NULL
      AND CARDINALITY(pop.fault_codes) > 0
      AND CONTAINS(pop.fault_codes, dtc)
      AND sr.service_date >= date_add('day', -pop.lookback_days, CURRENT_DATE)
    GROUP BY pop.campaign_id, pop.vin
),

-- Latest DMS RO image for each ro_id (interface.md § 7 latest-image pattern).
-- ROW_NUMBER partitioned by ro_id ordered by _seq_no DESC: _rn = 1 is the latest.
-- NEVER add a record_kind filter — FI bookings have record_kind = NULL and must
-- be visible.  A record_kind filter would silently drop them (interface.md § 7).
latest_ros AS (
    SELECT ro_id, vehicle_vin, status, updated_at, lines
    FROM (
        SELECT
            ro_id,
            vehicle_vin,
            status,
            updated_at,
            lines,
            ROW_NUMBER() OVER (
                PARTITION BY ro_id
                ORDER BY _seq_no DESC
            ) AS _rn
        FROM dms_staging.repair_orders
        -- NOTE: no record_kind filter here — FI bookings have record_kind = NULL
    )
    WHERE _rn = 1
),

-- Remedied via DMS RO (condition a, interface.md § 3):
-- Exact closed-status list: 'Ready', 'Delivered', 'Invoiced'.
-- COMPLETED (46 rows, legacy), Closed (administrative), scheduled (2 rows) are excluded.
-- The recall line in the JSON lines array must match pay_type='recall'
-- AND recall_campaign_id = this campaign_id (F1.C / W14a).
-- remedied_on: DATE(from_iso8601_timestamp(updated_at)) — call 23; DMS writes ISO 8601
-- with an offset; no closed_at in the lake; DMS ROs have no repair_date column.
--
-- Call 32 / C2: one row per (campaign_id, vin) — GROUP BY with MIN aggregation.
-- When a VIN has multiple qualifying ROs (e.g. two attempts both reaching Invoiced),
-- the EARLIEST remedied_on wins; MIN_BY picks the corresponding ro_id.
-- interface.md § 3 records this tie-break rule.
remedied_dms AS (
    SELECT
        pop.campaign_id,
        pop.vin,
        MIN_BY(lr.ro_id,   DATE(from_iso8601_timestamp(lr.updated_at))) AS remedy_ref,
        MIN(DATE(from_iso8601_timestamp(lr.updated_at)))                 AS remedied_on
    FROM population pop
    JOIN latest_ros lr ON lr.vehicle_vin = pop.vin
    WHERE lr.status IN ('Ready', 'Delivered', 'Invoiced')
      AND CARDINALITY(
              FILTER(
                  CAST(json_parse(lr.lines) AS ARRAY(JSON)),
                  line -> json_extract_scalar(line, '$.pay_type') = 'recall'
                         AND json_extract_scalar(line, '$.recall_campaign_id') = pop.campaign_id
              )
          ) > 0
    GROUP BY pop.campaign_id, pop.vin
),

-- Remedied via ADP service records (condition b, interface.md § 3):
-- service_type = 'safety_recall' AND linked_campaign_id matches this campaign.
-- remedied_on = service_date.
--
-- Call 32 / C2: one row per (campaign_id, vin) — GROUP BY with MIN aggregation.
-- Earliest service_date wins when multiple safety_recall records exist for one VIN.
remedied_adp AS (
    SELECT
        pop.campaign_id,
        pop.vin,
        MIN_BY(sr.service_id, sr.service_date) AS remedy_ref,
        MIN(sr.service_date)                    AS remedied_on
    FROM population pop
    JOIN adp_${stage}_service_records.service_records sr
      ON sr.vin = pop.vin
         AND sr.service_type = 'safety_recall'
         AND sr.linked_campaign_id = pop.campaign_id
    GROUP BY pop.campaign_id, pop.vin
)

-- Final output: one row per (campaign_id, vin) in the population.
-- match_basis: CONFIRMED when a confirmed_signals row exists, POPULATION otherwise.
-- remedied: TRUE when either a DMS RO or an ADP service record confirms the remedy.
-- DMS remedy takes precedence for remedy_ref and remedied_on; ADP is the fallback.
-- managed_as_of: the snapshot_date the view read from managed_vehicles (staleness signal).
SELECT
    pop.campaign_id,
    pop.vin,
    pop.fleet_id,
    CASE
        WHEN cs.vin IS NOT NULL THEN 'CONFIRMED'
        ELSE 'POPULATION'
    END                                                AS match_basis,
    cs.confirming_code,
    cs.confirming_seen_on,
    cs.confirming_source,
    CASE
        WHEN rdms.vin IS NOT NULL OR radp.vin IS NOT NULL THEN TRUE
        ELSE FALSE
    END                                                AS remedied,
    COALESCE(rdms.remedy_ref, radp.remedy_ref)         AS remedy_ref,
    COALESCE(rdms.remedied_on, radp.remedied_on)       AS remedied_on,
    pop.catalog_version                                AS rule_version,
    ns.snapshot_date                                   AS managed_as_of
FROM population pop
CROSS JOIN newest_snapshot ns
LEFT JOIN confirmed_signals cs
       ON cs.campaign_id = pop.campaign_id AND cs.vin = pop.vin
LEFT JOIN remedied_dms rdms
       ON rdms.campaign_id = pop.campaign_id AND rdms.vin = pop.vin
LEFT JOIN remedied_adp radp
       ON radp.campaign_id = pop.campaign_id AND radp.vin = pop.vin
