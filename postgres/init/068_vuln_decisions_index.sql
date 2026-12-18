-- 068_vuln_decisions_index.sql — the mute and acknowledge checks look up active decisions per finding by CVE and
-- product (the scope conditions are OR-ed, so the cluster-led index of 062 cannot be used). Without this index each
-- check read every decision: measured on 317k open findings, the public API's vulnerability summary 76 s -> 6 s
-- (1.7 s with its CTE materialized) and the dashboard's vulnerability counts 15 s -> 1.4 s. Idempotent.
CREATE INDEX IF NOT EXISTS ix_vuln_decisions_cve_product ON vuln.decisions (cve, product) WHERE ended_at IS NULL;
