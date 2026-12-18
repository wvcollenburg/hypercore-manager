-- =============================================================================
-- 067_public_api.sql
-- The public API (plans/PLAN-public-api.md, plans/SPEC-public-api-v1.md), phase P1: API clients with
-- Bearer tokens, their usage counters and the optional per-call log, the install-wide on/off switch,
-- and the built-in "API reader" role. Idempotent.
-- =============================================================================

-- on/off for the whole installation (off: every /public-api/ path answers 404)
CREATE TABLE IF NOT EXISTS config.api_settings (
    id          SMALLINT    PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    enabled     BOOLEAN     NOT NULL DEFAULT FALSE,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by  TEXT
);
INSERT INTO config.api_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
-- when it was last switched on: days without a call count from here (an API switched off for months does not
-- make every client "unused" the moment it is back)
ALTER TABLE config.api_settings ADD COLUMN IF NOT EXISTS enabled_at TIMESTAMPTZ;

-- one row per integration. The token is hcm_<key_id>_<secret>; only its SHA-256 is kept.
CREATE TABLE IF NOT EXISTS config.api_clients (
    client_id            UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    key_id               TEXT        NOT NULL UNIQUE,                       -- the token's public part (lookup)
    token_hash           TEXT        NOT NULL,                              -- sha256 hex of the whole token
    token_issued_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    name                 TEXT        NOT NULL,
    description          TEXT,
    scope_kind           TEXT        NOT NULL CHECK (scope_kind IN ('root', 'node', 'cluster')),
    node_id              UUID        REFERENCES config.folders (folder_id) ON DELETE CASCADE,
    cluster_id           UUID        REFERENCES config.clusters (cluster_id) ON DELETE CASCADE,
    role_id              UUID        NOT NULL REFERENCES config.roles (role_id) ON DELETE RESTRICT,
    expires_at           TIMESTAMPTZ NOT NULL,
    enabled              BOOLEAN     NOT NULL DEFAULT TRUE,
    disabled_reason      TEXT        CHECK (disabled_reason IS NULL OR disabled_reason IN ('revoked', 'inactive', 'expired')),
    disabled_at          TIMESTAMPTZ,
    contact_email        TEXT        NOT NULL,
    contact_verified_at  TIMESTAMPTZ,
    contact_token_hash   TEXT,                                              -- the confirmation link, until used
    contact_token_until  TIMESTAMPTZ,
    ip_allowlist         TEXT[]      NOT NULL DEFAULT '{}',                 -- CIDRs; empty = any address
    log_calls            BOOLEAN     NOT NULL DEFAULT FALSE,                -- every call, not only hourly counts
    vuln_events_from     TEXT        NOT NULL DEFAULT 'critical' CHECK (vuln_events_from IN ('critical', 'high')),
    last_used_at         TIMESTAMPTZ,
    last_used_ip         TEXT,
    warned_unused_at     TIMESTAMPTZ,                                       -- the 2-weeks-unused mail
    warned_expiry_at     TIMESTAMPTZ,                                       -- the expiry-coming mail
    rate_flagged_at      TIMESTAMPTZ,                                       -- regular use above the flag level
    rate_approved_peak   INTEGER,                                           -- calls a minute an admin approved
    rate_approved_reason TEXT,
    rate_approved_at     TIMESTAMPTZ,
    rate_approved_by     TEXT,
    created_by           TEXT,
    created_by_user      UUID        REFERENCES config.users (user_id) ON DELETE SET NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (
        (scope_kind = 'root'    AND node_id IS NULL AND cluster_id IS NULL) OR
        (scope_kind = 'node'    AND node_id IS NOT NULL AND cluster_id IS NULL) OR
        (scope_kind = 'cluster' AND cluster_id IS NOT NULL AND node_id IS NULL)
    )
);
CREATE INDEX IF NOT EXISTS ix_api_clients_node ON config.api_clients (node_id);
CREATE INDEX IF NOT EXISTS ix_api_clients_cluster ON config.api_clients (cluster_id);
CREATE UNIQUE INDEX IF NOT EXISTS ux_api_clients_name ON config.api_clients (lower(name));

-- the rate limit: calls per client per minute (kept a quarter of an hour)
CREATE TABLE IF NOT EXISTS config.api_rate (
    client_id  UUID        NOT NULL REFERENCES config.api_clients (client_id) ON DELETE CASCADE,
    minute     TIMESTAMPTZ NOT NULL,
    calls      INTEGER     NOT NULL DEFAULT 0,
    PRIMARY KEY (client_id, minute)
);

-- usage per client per hour (the default logging; kept 400 days)
CREATE TABLE IF NOT EXISTS config.api_usage (
    client_id    UUID        NOT NULL REFERENCES config.api_clients (client_id) ON DELETE CASCADE,
    hour         TIMESTAMPTZ NOT NULL,
    calls        INTEGER     NOT NULL DEFAULT 0,
    errors       INTEGER     NOT NULL DEFAULT 0,
    limited      INTEGER     NOT NULL DEFAULT 0,                          -- answered 429
    peak_minute  INTEGER     NOT NULL DEFAULT 0,                          -- the busiest minute of the hour
    ips          TEXT[]      NOT NULL DEFAULT '{}',                       -- source addresses (at most 20)
    PRIMARY KEY (client_id, hour)
);

-- every call, for clients set to it (kept 90 days)
CREATE TABLE IF NOT EXISTS config.api_calls (
    id           BIGSERIAL   PRIMARY KEY,
    client_id    UUID        NOT NULL REFERENCES config.api_clients (client_id) ON DELETE CASCADE,
    at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    method       TEXT        NOT NULL,
    path         TEXT        NOT NULL,                                    -- without the query string
    status       INTEGER     NOT NULL,
    ip           TEXT,
    duration_ms  INTEGER
);
CREATE INDEX IF NOT EXISTS ix_api_calls_client ON config.api_calls (client_id, at DESC);
CREATE INDEX IF NOT EXISTS ix_api_calls_at ON config.api_calls (at);

-- a wrong API token counts as a failed login of its source address (access.login_failures, the IP limit)
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'login_failures_step_check') THEN
        ALTER TABLE config.login_failures DROP CONSTRAINT login_failures_step_check;
    END IF;
    ALTER TABLE config.login_failures ADD CONSTRAINT login_failures_step_check
        CHECK (step IN ('password', 'otp', 'api_token'));
END $$;

-- the built-in role for API clients (its permissions live in dashboard/rbac.py)
-- (a custom root role already called "API reader" keeps its name: the template then takes another)
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM config.roles WHERE builtin_key = 'api_reader') THEN
        INSERT INTO config.roles (name, builtin_key, description)
        SELECT CASE WHEN EXISTS (SELECT 1 FROM config.roles WHERE node_id IS NULL AND lower(name) = 'api reader')
                    THEN 'API reader (built-in)' ELSE 'API reader' END,
               'api_reader',
               'For API clients: reads clusters, VMs, alerts, backups and vulnerabilities; changes nothing.';
    END IF;
END $$;

-- ── P3: the event stream (plans/SPEC-public-api-v1.md 3.13) ────────────────────────────────────────────
-- Append-only. Written where the source notices it (collector, backup service, Foresight, dashboard) through
-- shared/hcm_events.py; read by GET /public-api/v1/events with an id cursor. A reader only sees rows whose
-- created_at is a few seconds old, so a writer that committed late never lets a poller skip it.
CREATE SCHEMA IF NOT EXISTS events;
CREATE TABLE IF NOT EXISTS events.log (
    id          BIGSERIAL   PRIMARY KEY,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    at          TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),   -- when it happened (the source's time)
    type        TEXT        NOT NULL,
    state       TEXT        NOT NULL CHECK (state IN ('open', 'resolved', 'none')),
    severity    TEXT        NOT NULL CHECK (severity IN ('critical', 'warning', 'notice', 'info')),
    dedup_key   TEXT,
    cluster_id  UUID,
    folder_id   UUID,
    vm_uuid     TEXT,
    node_uuid   TEXT,
    title       TEXT        NOT NULL,
    detail      TEXT,
    link        TEXT,                                            -- a path in HCM ('/'), made absolute on read
    data        JSONB
);
CREATE INDEX IF NOT EXISTS ix_events_log_created ON events.log (created_at);
CREATE INDEX IF NOT EXISTS ix_events_log_dedup ON events.log (dedup_key, id DESC);

-- the problems open right now: one row per dedup_key (rule 2: one open problem per key)
CREATE TABLE IF NOT EXISTS events.open (
    dedup_key   TEXT        PRIMARY KEY,
    type        TEXT        NOT NULL,
    severity    TEXT        NOT NULL,
    cluster_id  UUID,
    vm_uuid     TEXT,
    event_id    BIGINT,
    opened_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    title       TEXT,
    data        JSONB
);
CREATE INDEX IF NOT EXISTS ix_events_open_type ON events.open (type, cluster_id);

-- a change counter on findings, so GET /vulnerabilities/findings?since= returns what changed. Only a change a
-- reader cares about counts (a rescan that only moves last_seen does not); a mute or ack counts for the findings
-- it covers.
CREATE SEQUENCE IF NOT EXISTS vuln.findings_change_seq;
ALTER TABLE vuln.findings ADD COLUMN IF NOT EXISTS change_seq BIGINT;
ALTER TABLE vuln.findings ADD COLUMN IF NOT EXISTS changed_at TIMESTAMPTZ;
CREATE OR REPLACE FUNCTION vuln.findings_mark_change() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'INSERT' OR (NEW.state, NEW.severity, NEW.kev, NEW.exploited, NEW.fixed_in, NEW.kb, NEW.cvss)
                           IS DISTINCT FROM (OLD.state, OLD.severity, OLD.kev, OLD.exploited, OLD.fixed_in, OLD.kb, OLD.cvss)
                        OR NEW.change_seq IS DISTINCT FROM OLD.change_seq THEN
        IF TG_OP = 'INSERT' OR NEW.change_seq IS NOT DISTINCT FROM OLD.change_seq THEN
            NEW.change_seq := nextval('vuln.findings_change_seq');
        END IF;
        NEW.changed_at := clock_timestamp();
    END IF;
    RETURN NEW;
END $$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS findings_mark_change ON vuln.findings;
CREATE TRIGGER findings_mark_change BEFORE INSERT OR UPDATE ON vuln.findings
    FOR EACH ROW EXECUTE FUNCTION vuln.findings_mark_change();

CREATE OR REPLACE FUNCTION vuln.decisions_mark_findings() RETURNS trigger AS $$
BEGIN
    UPDATE vuln.findings SET change_seq = nextval('vuln.findings_change_seq')
     WHERE cluster_id = NEW.cluster_id AND cve = NEW.cve AND product = NEW.product AND state <> 'fixed';
    RETURN NEW;
END $$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS decisions_mark_findings ON vuln.decisions;
-- only what a finding's `decision` shows (bookkeeping such as reminded_at or verify_state is no change)
CREATE TRIGGER decisions_mark_findings AFTER INSERT OR UPDATE OF kind, reason, due_date, expires_at, ended_at
    ON vuln.decisions FOR EACH ROW EXECUTE FUNCTION vuln.decisions_mark_findings();

UPDATE vuln.findings SET change_seq = nextval('vuln.findings_change_seq') WHERE change_seq IS NULL;
CREATE INDEX IF NOT EXISTS ix_vuln_findings_change ON vuln.findings (change_seq);

-- ── P4: push (webhooks and syslog) ─────────────────────────────────────────────────────────────────
-- A push target gets the events of its place in the tree, in order, from events.log (cursor = the last event id
-- handled). One event at a time per target: a failure retries with backoff, and after 24 hours that event is
-- given up (dead) so one bad event cannot hold the target forever.
CREATE TABLE IF NOT EXISTS config.push_targets (
    target_id      UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    name           TEXT        NOT NULL,
    kind           TEXT        NOT NULL CHECK (kind IN ('webhook', 'syslog')),
    enabled        BOOLEAN     NOT NULL DEFAULT TRUE,
    url            TEXT,                                               -- webhook
    host           TEXT,                                               -- syslog
    port           INTEGER     CHECK (port IS NULL OR port BETWEEN 1 AND 65535),
    tls            BOOLEAN     NOT NULL DEFAULT TRUE,                  -- syslog over TLS (RFC 5425)
    tls_verify     BOOLEAN     NOT NULL DEFAULT TRUE,
    format         TEXT        NOT NULL DEFAULT 'json' CHECK (format IN ('json', 'cef')),
    secret_enc     TEXT,                                               -- webhook HMAC secret, hcm_crypto
    scope_kind     TEXT        NOT NULL CHECK (scope_kind IN ('root', 'node', 'cluster')),
    node_id        UUID        REFERENCES config.folders (folder_id) ON DELETE CASCADE,
    cluster_id     UUID        REFERENCES config.clusters (cluster_id) ON DELETE CASCADE,
    types          TEXT[]      NOT NULL DEFAULT '{}',                  -- event types or prefixes (backup.*); empty = all
    min_severity   TEXT        NOT NULL DEFAULT 'info' CHECK (min_severity IN ('critical', 'warning', 'notice', 'info')),
    vuln_events_from TEXT      NOT NULL DEFAULT 'critical' CHECK (vuln_events_from IN ('critical', 'high')),
    cursor         BIGINT      NOT NULL DEFAULT 0,
    retry_event    BIGINT,                                             -- the event being retried
    retry_count    INTEGER     NOT NULL DEFAULT 0,
    retry_first_at TIMESTAMPTZ,
    retry_at       TIMESTAMPTZ,
    last_ok_at     TIMESTAMPTZ,
    last_error     TEXT,
    last_error_at  TIMESTAMPTZ,
    created_by     TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT push_targets_scope CHECK ((scope_kind = 'root' AND node_id IS NULL AND cluster_id IS NULL)
                                      OR (scope_kind = 'node' AND node_id IS NOT NULL AND cluster_id IS NULL)
                                      OR (scope_kind = 'cluster' AND cluster_id IS NOT NULL AND node_id IS NULL)),
    CONSTRAINT push_targets_kind CHECK ((kind = 'webhook' AND url IS NOT NULL)
                                     OR (kind = 'syslog' AND host IS NOT NULL AND port IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_push_targets_name ON config.push_targets (lower(name));

CREATE TABLE IF NOT EXISTS config.push_deliveries (
    id           BIGSERIAL   PRIMARY KEY,
    target_id    UUID        NOT NULL REFERENCES config.push_targets (target_id) ON DELETE CASCADE,
    event_id     BIGINT,                                               -- NULL for a test message
    at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    attempt      INTEGER     NOT NULL DEFAULT 1,
    outcome      TEXT        NOT NULL CHECK (outcome IN ('ok', 'failed', 'dead', 'test_ok', 'test_failed')),
    status       INTEGER,                                              -- HTTP status of a webhook
    error        TEXT,
    duration_ms  INTEGER
);
CREATE INDEX IF NOT EXISTS ix_push_deliveries_target ON config.push_deliveries (target_id, id DESC);
CREATE INDEX IF NOT EXISTS ix_push_deliveries_at ON config.push_deliveries (at);
