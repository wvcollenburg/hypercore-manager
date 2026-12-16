-- =============================================================================
-- 064_proxy_not_backed_up.sql
-- Backup proxies are not backed up (plans/PLAN-vuln-scan.md, key store, decision 1): a proxy holds the
-- write-only key store, which must not live on in a restore point; a lost proxy is redeployed instead.
-- Existing plans of a VM registered as a proxy are paused and leave their schedule, and a SKIPPED run says
-- why in the run history. Their restore points stay until deleted by hand (retention only runs inside a
-- plan's own runs). New plans for proxy VMs are refused by the API, and a plan whose VM becomes a proxy
-- later is paused at its next run (backup/jobs.py run_plan). Idempotent: a paused plan is not touched again.
-- =============================================================================
DO $$
BEGIN
    WITH paused AS (
        UPDATE backup.plans s SET enabled = FALSE, policy_id = NULL, updated_at = NOW()
          FROM backup.proxies x
         WHERE x.cluster_id = s.cluster_id AND x.vm_uuid = s.vm_uuid AND s.enabled
        RETURNING s.id, s.mode
    )
    INSERT INTO backup.runs (schedule_id, status, message, finished_at, mode)
    SELECT id, 'SKIPPED',
           'Not backed up: this VM is a backup proxy. Proxies are redeployed, not restored: they hold the key store, '
           || 'which must not live on in a backup. The plan is paused; its restore points stay until deleted.',
           NOW(), mode
      FROM paused;
END $$;
