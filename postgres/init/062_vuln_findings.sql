-- =============================================================================
-- 062_vuln_findings.sql
-- Vulnerability scan, phases 3 and 4 (plans/PLAN-vuln-scan.md): what the scanner service found in each VM's
-- inventory, and what people decided about it.
--
-- A finding is keyed by VM + CVE + product (source package, 'Windows'), so notes and decisions survive rescans
-- and version changes. Its state moves open -> fixed (a later match no longer finds it) -> reopened (it came
-- back: a restore from an old point, a downgrade). vm_status holds the latest match per VM: the counts, the
-- remediations (what to do, grouped), the summary of findings without a fix, apps, end of life.
-- Idempotent.
-- =============================================================================

CREATE SCHEMA IF NOT EXISTS vuln;

CREATE TABLE IF NOT EXISTS vuln.findings (
    id            BIGSERIAL   PRIMARY KEY,
    cluster_id    UUID        NOT NULL,
    vm_uuid       TEXT        NOT NULL,
    cve           TEXT        NOT NULL,
    product       TEXT        NOT NULL,          -- source package, or 'Windows'
    installed     TEXT,
    fixed_in      TEXT,
    severity      TEXT        NOT NULL DEFAULT 'unknown',
    cvss          REAL,
    epss          REAL,
    epss_pct      REAL,
    kev           BOOLEAN     NOT NULL DEFAULT FALSE,
    exploited     BOOLEAN     NOT NULL DEFAULT FALSE,   -- MSRC: exploitation detected
    source        TEXT        NOT NULL,          -- grype | msrc
    remediation   TEXT,                          -- the remediation group's key (vm_status.remediations)
    kb            TEXT,
    title         TEXT,
    state         TEXT        NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'reopened', 'fixed')),
    first_seen    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    fixed_at      TIMESTAMPTZ,
    reopened_at   TIMESTAMPTZ,
    UNIQUE (cluster_id, vm_uuid, cve, product)
);
CREATE INDEX IF NOT EXISTS ix_vuln_findings_open ON vuln.findings (cluster_id, vm_uuid) WHERE state <> 'fixed';
CREATE INDEX IF NOT EXISTS ix_vuln_findings_cve ON vuln.findings (cve);

-- the latest match per VM
CREATE TABLE IF NOT EXISTS vuln.vm_status (
    cluster_id     UUID        NOT NULL,
    vm_uuid        TEXT        NOT NULL,
    vm_name        TEXT,
    inventory_id   BIGINT,
    matched_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    data_version   DOUBLE PRECISION,           -- the scanner's data as of this match (re-match when newer)
    systems        JSONB,                      -- per OS on the disks: os facts, kernel, end of life, latest update
    remediations   JSONB,
    nofix          JSONB,
    apps           JSONB,
    notes          JSONB,
    sources        JSONB,
    counts         JSONB,                      -- open findings by severity, kev, muted, apps outdated, nofix
    eol_status     TEXT,
    error          TEXT,
    PRIMARY KEY (cluster_id, vm_uuid)
);

-- notes on a finding: visible to the author, peers at the same level and people higher up (the dashboard
-- decides with author_rank / author_node: the highest place through which the author reached the VM)
CREATE TABLE IF NOT EXISTS vuln.notes (
    id            BIGSERIAL   PRIMARY KEY,
    cluster_id    UUID        NOT NULL,
    vm_uuid       TEXT        NOT NULL,
    cve           TEXT        NOT NULL,
    product       TEXT        NOT NULL,
    text          TEXT        NOT NULL CHECK (length(text) BETWEEN 1 AND 4000),
    author        TEXT        NOT NULL,
    author_rank   TEXT        NOT NULL CHECK (author_rank IN ('root', 'node', 'cluster', 'vm')),
    author_node   UUID,                        -- with rank 'node'
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS ix_vuln_notes_finding ON vuln.notes (cluster_id, vm_uuid, cve, product);

-- acknowledge ("seen, being handled": still counted) and mute ("do not count or alert": never private,
-- reason and expiry required, lifted automatically when the risk changes)
CREATE TABLE IF NOT EXISTS vuln.decisions (
    id            BIGSERIAL   PRIMARY KEY,
    kind          TEXT        NOT NULL CHECK (kind IN ('ack', 'mute')),
    cluster_id    UUID        NOT NULL,
    scope         TEXT        NOT NULL DEFAULT 'vm' CHECK (scope IN ('vm', 'cluster', 'folder')),
    vm_uuid       TEXT,                        -- scope 'vm'
    folder_id     UUID,                        -- scope 'folder'
    cve           TEXT        NOT NULL,
    product       TEXT        NOT NULL,
    reason        TEXT        CHECK (reason IS NULL OR reason IN ('vendor', 'mitigated', 'accepted', 'false_positive')),
    due_date      DATE,                        -- ack: when it should be handled
    expires_at    TIMESTAMPTZ,                 -- mute: required, at most a year
    severity_at   TEXT,                        -- the finding's severity and KEV state when muted
    kev_at        BOOLEAN,
    created_by    TEXT        NOT NULL,
    author_rank   TEXT        NOT NULL CHECK (author_rank IN ('root', 'node', 'cluster', 'vm')),
    author_node   UUID,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ended_at      TIMESTAMPTZ,
    ended_by      TEXT,
    end_reason    TEXT        CHECK (end_reason IS NULL OR end_reason IN ('lifted', 'expired', 'kev', 'severity', 'fixed', 'replaced')),
    reminded_at   TIMESTAMPTZ,
    CHECK (kind <> 'mute' OR (reason IS NOT NULL AND expires_at IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS ix_vuln_decisions_active ON vuln.decisions (cluster_id, cve, product) WHERE ended_at IS NULL;

-- mails about findings: the backup service queues them, the dashboard (which knows the people) sends them.
-- Counts and a link only, never the findings themselves: a findings list is a map of what is vulnerable where.
--   new       new critical or known-exploited findings (not on a VM's first match: everything is new then)
--   unmuted   a mute was lifted by HCM (the CVE became known exploited, its severity rose): to the muter
--   expiring  a mute ends within a week: to the muter
CREATE TABLE IF NOT EXISTS vuln.mail_queue (
    id              BIGSERIAL   PRIMARY KEY,
    kind            TEXT        NOT NULL CHECK (kind IN ('new', 'unmuted', 'expiring')),
    folder_id       UUID,
    cluster_id      UUID,
    recipient       TEXT,                        -- unmuted / expiring: the muter (closest admin when not mailable)
    counts          JSONB,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    mail_claimed_at TIMESTAMPTZ,
    mailed_at       TIMESTAMPTZ,
    mail_result     TEXT
);
CREATE INDEX IF NOT EXISTS ix_vuln_mail_queue_open ON vuln.mail_queue (created_at) WHERE mail_claimed_at IS NULL;
