-- 066_vuln_check_results.sql — answers to mitigation checks the proxy evaluates itself (registry values, configuration
-- lines; plans/PLAN-vuln-scan.md, "Verified mitigations"). Kept with the read that answered them, apart from the
-- inventory: {check key: {holds: true | false | null, detail}}. Never a value read from the guest.
ALTER TABLE vuln.scans ADD COLUMN IF NOT EXISTS check_results JSONB;
