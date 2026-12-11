-- recall_campaigns_received — Athena DDL (task 2.2)
-- ====================================================
-- View: adp_${stage}_fleet_recall.recall_campaigns_received
-- Purpose: Campaigns that have "arrived" in the feed (received_date <= CURRENT_DATE).
--
-- interface.md § 2:
--   SELECT * FROM recall_campaigns WHERE received_date <= CURRENT_DATE
--
-- Future-dated campaigns become visible automatically on their received_date
-- with no job or import step.  The AVX agent, CMS screens, and
-- recall_vehicle_status all read this view, not the base table.
--
-- Portable Athena engine v3 (Trino) SQL.
--
-- Usage: python3 recall_campaigns/apply_ddl.py --stage staging

CREATE OR REPLACE VIEW adp_${stage}_fleet_recall.recall_campaigns_received AS
SELECT *
FROM adp_${stage}_fleet_recall.recall_campaigns
WHERE received_date <= CURRENT_DATE
