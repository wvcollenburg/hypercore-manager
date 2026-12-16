-- 063_vuln_unchecked.sql — known-exploited CVEs the scan cannot check, per VM (plans/PLAN-vuln-scan.md, "not checked").
-- The scanner lists recent CISA KEV entries no source covers (.NET Framework, Exchange, appliances) and, per VM, those
-- whose product looks installed there. They are not findings (nothing says whether the VM is patched): they ask
-- for a check by hand. Idempotent.

ALTER TABLE vuln.vm_status ADD COLUMN IF NOT EXISTS unchecked JSONB;
