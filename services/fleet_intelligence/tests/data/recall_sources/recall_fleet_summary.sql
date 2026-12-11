-- recall_fleet_summary — Athena DDL (task 2.2)
-- ================================================
-- View: adp_${stage}_fleet_recall.recall_fleet_summary
-- One row per (fleet_id, campaign_id).  Aggregates recall_vehicle_status.
--
-- Column contract (interface.md § 4):
--   confirmed     — VINs with match_basis = 'CONFIRMED' AND NOT remedied
--   population    — VINs with match_basis = 'POPULATION' AND NOT remedied
--   remedied      — VINs with remedied = true (any match_basis)
--   completion_pct — ROUND(100.0 * remedied / NULLIF(confirmed+population+remedied, 0), 2)
--
-- Design constraint (PRD Must Have 9 / spec D2):
--   NO column sums confirmed + population.  The two counts remain separate.
--   completion_pct uses the total row count (confirmed + population + remedied = COUNT(*))
--   which is equivalent and avoids a forbidden combined column.
--
-- Portable Athena engine v3 (Trino) SQL.
--
-- Usage: python3 recall_campaigns/apply_ddl.py --stage staging

CREATE OR REPLACE VIEW adp_${stage}_fleet_recall.recall_fleet_summary AS
SELECT
    fleet_id,
    campaign_id,
    CAST(
        COUNT(CASE WHEN match_basis = 'CONFIRMED' AND NOT remedied THEN 1 END)
        AS BIGINT
    )                                                                    AS confirmed,
    CAST(
        COUNT(CASE WHEN match_basis = 'POPULATION' AND NOT remedied THEN 1 END)
        AS BIGINT
    )                                                                    AS population,
    CAST(
        COUNT(CASE WHEN remedied THEN 1 END)
        AS BIGINT
    )                                                                    AS remedied,
    ROUND(
        100.0
        * CAST(COUNT(CASE WHEN remedied THEN 1 END) AS DOUBLE)
        / NULLIF(CAST(COUNT(*) AS DOUBLE), 0.0),
        2
    )                                                                    AS completion_pct
FROM adp_${stage}_fleet_recall.recall_vehicle_status
GROUP BY fleet_id, campaign_id
