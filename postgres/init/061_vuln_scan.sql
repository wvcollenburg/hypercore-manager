-- =============================================================================
-- 061_vuln_scan.sql
-- Vulnerability scan, phase 2 (plans/PLAN-vuln-scan.md): where VM inventories come from and where they go.
--
-- The proxy reads what is installed from a VM's disks, read-only: during a backup run from the clones the
-- backup already attached, otherwise from a short-lived scan snapshot taken inside the folder's hours. HCM
-- stores the result; matching it against vulnerability data (phase 3) reads it from here. An inventory is
-- stored once per distinct content (most days nothing changes); every attempt is a row in vuln.scans.
-- Off by default, per folder. Idempotent.
-- =============================================================================

CREATE SCHEMA IF NOT EXISTS vuln;

-- per folder; no row = the defaults (off). folder_id NULL = the unfiled clusters.
CREATE TABLE IF NOT EXISTS vuln.settings (
    id                  SERIAL      PRIMARY KEY,
    folder_id           UUID        REFERENCES config.folders (folder_id) ON DELETE CASCADE,
    enabled             BOOLEAN     NOT NULL DEFAULT FALSE,
    max_age_days        INTEGER     NOT NULL DEFAULT 7 CHECK (max_age_days BETWEEN 0 AND 90),  -- 0 = never a scan snapshot
    hours_from          TEXT        NOT NULL DEFAULT '01:00',      -- scan snapshots only, local to each cluster
    hours_until         TEXT        NOT NULL DEFAULT '06:00',
    time_limit_seconds  INTEGER     NOT NULL DEFAULT 300 CHECK (time_limit_seconds BETWEEN 60 AND 900),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by          TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_vuln_settings_folder
    ON vuln.settings (COALESCE(folder_id, '00000000-0000-0000-0000-000000000000'::uuid));

-- what was installed; one row per distinct content per VM (digest = sha256 of the canonical JSON)
CREATE TABLE IF NOT EXISTS vuln.inventories (
    id          BIGSERIAL   PRIMARY KEY,
    cluster_id  UUID        NOT NULL,
    vm_uuid     TEXT        NOT NULL,
    digest      TEXT        NOT NULL,
    data        JSONB       NOT NULL,                              -- {systems: [...]} as the proxy returned it
    first_seen  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (cluster_id, vm_uuid, digest)
);

-- every scan attempt
CREATE TABLE IF NOT EXISTS vuln.scans (
    id               BIGSERIAL   PRIMARY KEY,
    cluster_id       UUID        NOT NULL,
    vm_uuid          TEXT        NOT NULL,
    vm_name          TEXT,
    source           TEXT        NOT NULL CHECK (source IN ('backup', 'snapshot')),
    run_id           BIGINT,                                       -- the backup run it rode along with
    proxy_id         BIGINT,
    status           TEXT        NOT NULL DEFAULT 'running'
                     CHECK (status IN ('running', 'ok', 'partial', 'unchanged', 'not_scanned', 'error')),
    inventory_id     BIGINT      REFERENCES vuln.inventories (id) ON DELETE SET NULL,
    notes            JSONB,                                        -- the proxy's notes (locked volume, no package db, ...)
    detail           TEXT,                                         -- why not scanned / the error
    mount_id         TEXT,                                         -- the proxy mount, until its unmount is confirmed
    snapshot_uuid    TEXT,                                         -- a scan snapshot, until it is deleted
    leftover_clones  TEXT[]      NOT NULL DEFAULT '{}',            -- clones not detached yet (the sweep retries)
    started_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at      TIMESTAMPTZ,
    duration_s       REAL
);
CREATE INDEX IF NOT EXISTS ix_vuln_scans_vm ON vuln.scans (cluster_id, vm_uuid, id DESC);
CREATE INDEX IF NOT EXISTS ix_vuln_scans_open ON vuln.scans (id)
    WHERE status = 'running' OR mount_id IS NOT NULL OR snapshot_uuid IS NOT NULL OR cardinality(leftover_clones) > 0;
