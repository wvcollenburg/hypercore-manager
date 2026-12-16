-- =============================================================================
-- 065_vuln_mitigations_tags.sql
-- Verified mitigations and tag-scoped mutes (plans/PLAN-vuln-scan.md).
--
-- A "mitigated" mute on one VM may carry checks (service disabled, firewall rule present and enabled, package or
-- program absent: backup/mitigations.py). Every read of the VM re-verifies them; when one no longer holds in a
-- read made after the mute was set, the mute is lifted (end_reason 'mitigation') and the muter and the folder's
-- closest admin are mailed (kind 'mitigation': counts and a link only).
--
-- A mute may also cover every VM carrying a HyperCore tag on that cluster (scope 'tag'): an appliance type on many
-- VMs. A VM's tags are kept with its status, as read from HyperCore when it was last scanned. Idempotent.
-- =============================================================================
ALTER TABLE vuln.decisions ADD COLUMN IF NOT EXISTS checks        JSONB;        -- [{kind, name}]
ALTER TABLE vuln.decisions ADD COLUMN IF NOT EXISTS verify_state  TEXT;         -- holds | fails | unknown | pending
ALTER TABLE vuln.decisions ADD COLUMN IF NOT EXISTS verify_detail JSONB;        -- what each check found
ALTER TABLE vuln.decisions ADD COLUMN IF NOT EXISTS verified_at   TIMESTAMPTZ;  -- the read the state comes from
ALTER TABLE vuln.decisions ADD COLUMN IF NOT EXISTS tag           TEXT;         -- scope 'tag'

ALTER TABLE vuln.decisions DROP CONSTRAINT IF EXISTS decisions_scope_check;
ALTER TABLE vuln.decisions ADD CONSTRAINT decisions_scope_check CHECK (scope IN ('vm', 'tag', 'cluster', 'folder'));
ALTER TABLE vuln.decisions DROP CONSTRAINT IF EXISTS decisions_end_reason_check;
ALTER TABLE vuln.decisions ADD CONSTRAINT decisions_end_reason_check
    CHECK (end_reason IS NULL OR end_reason IN ('lifted', 'expired', 'kev', 'severity', 'fixed', 'replaced', 'mitigation'));
ALTER TABLE vuln.decisions DROP CONSTRAINT IF EXISTS decisions_tag_check;
ALTER TABLE vuln.decisions ADD CONSTRAINT decisions_tag_check CHECK ((scope = 'tag') = (tag IS NOT NULL));
ALTER TABLE vuln.decisions DROP CONSTRAINT IF EXISTS decisions_checks_check;
ALTER TABLE vuln.decisions ADD CONSTRAINT decisions_checks_check
    CHECK (checks IS NULL OR (kind = 'mute' AND reason = 'mitigated' AND scope = 'vm'));
CREATE INDEX IF NOT EXISTS ix_vuln_decisions_checks ON vuln.decisions (cluster_id, vm_uuid)
    WHERE checks IS NOT NULL AND ended_at IS NULL;

ALTER TABLE vuln.mail_queue DROP CONSTRAINT IF EXISTS mail_queue_kind_check;
ALTER TABLE vuln.mail_queue ADD CONSTRAINT mail_queue_kind_check CHECK (kind IN ('new', 'unmuted', 'expiring', 'mitigation'));

ALTER TABLE vuln.vm_status ADD COLUMN IF NOT EXISTS tags TEXT[] NOT NULL DEFAULT '{}';
ALTER TABLE vuln.scans ADD COLUMN IF NOT EXISTS tags TEXT[] NOT NULL DEFAULT '{}';      -- the VM's HyperCore tags at the read
