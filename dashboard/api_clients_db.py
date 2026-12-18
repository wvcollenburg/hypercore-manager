"""
api_clients_db.py — storage of API clients, their usage and the public API switch (migration 067).

The rules live in api_tokens.py (pure); the management routes in api_clients_api.py; enforcement of a
token on a call in public_api.py. Every change is written to the access audit (config.access_audit).
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone

import psycopg2

import access_db
import api_tokens
import rbac
from access_db import AccessError

log = logging.getLogger('dashboard.api_clients')

_COLS = '''c.client_id::text AS client_id, c.key_id, c.name, c.description, c.scope_kind, c.node_id::text AS node_id,
           c.cluster_id::text AS cluster_id, c.role_id::text AS role_id, r.name AS role_name, r.builtin_key,
           r.permissions AS role_permissions, c.expires_at, c.enabled, c.disabled_reason, c.disabled_at,
           c.contact_email, c.contact_verified_at, c.ip_allowlist, c.log_calls, c.vuln_events_from, c.last_used_at,
           c.last_used_ip, c.token_issued_at, c.warned_unused_at, c.warned_expiry_at, c.rate_flagged_at,
           c.rate_approved_peak, c.rate_approved_reason, c.rate_approved_at, c.rate_approved_by, c.created_by,
           c.created_by_user::text AS created_by_user, c.created_at, c.updated_at'''
_FROM = 'FROM config.api_clients c JOIN config.roles r ON r.role_id = c.role_id'


def _connect():
    return access_db._connect()


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ── the switch ───────────────────────────────────────────────────────────────────────────────────────
_enabled_cache = {'at': 0.0, 'on': False}
_enabled_lock = threading.Lock()
_ENABLED_TTL = 5.0


def api_enabled() -> bool:
    """Is the public API switched on (cached a few seconds: every public call asks)."""
    with _enabled_lock:
        if time.time() - _enabled_cache['at'] < _ENABLED_TTL:
            return _enabled_cache['on']
    on = False
    try:
        conn = _connect()
        try:
            with conn.cursor() as cur:
                cur.execute('SELECT enabled FROM config.api_settings WHERE id = 1')
                row = cur.fetchone()
                on = bool(row and row['enabled'])
        finally:
            conn.close()
    except psycopg2.Error as exc:                       # before migration 067, or the database is down: off
        if not access_db._missing(exc):
            log.warning('public API switch unreadable: %s', exc)
    with _enabled_lock:
        _enabled_cache.update(at=time.time(), on=on)
    return on


def settings() -> dict:
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('SELECT enabled, enabled_at, updated_at, updated_by FROM config.api_settings WHERE id = 1')
            row = cur.fetchone() or {'enabled': False, 'enabled_at': None, 'updated_at': None, 'updated_by': None}
            return dict(row)
    finally:
        conn.close()


def set_enabled(on: bool, actor: str) -> None:
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('''INSERT INTO config.api_settings (id, enabled, enabled_at, updated_at, updated_by)
                           VALUES (1, %s, CASE WHEN %s THEN NOW() END, NOW(), %s)
                           ON CONFLICT (id) DO UPDATE SET enabled = EXCLUDED.enabled, updated_at = NOW(),
                             updated_by = EXCLUDED.updated_by,
                             enabled_at = CASE WHEN EXCLUDED.enabled AND NOT config.api_settings.enabled THEN NOW()
                                               ELSE config.api_settings.enabled_at END''', (bool(on), bool(on), actor))
            access_db.audit(cur, actor, 'api.enable' if on else 'api.disable', 'public API')
        conn.commit()
    finally:
        conn.close()
    with _enabled_lock:
        _enabled_cache['at'] = 0.0


# ── reads ────────────────────────────────────────────────────────────────────────────────────────────
def clients() -> list[dict]:
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f'SELECT {_COLS} {_FROM} ORDER BY lower(c.name)')
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def client(client_id: str) -> dict | None:
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f'SELECT {_COLS} {_FROM} WHERE c.client_id = %s', (client_id,))
            row = cur.fetchone()
            return dict(row) if row else None
    finally:
        conn.close()


def by_key(key_id: str) -> dict | None:
    """The row a token names, with its hash (for the check on a call). Never cached: a revoke counts at once."""
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f'SELECT {_COLS}, c.token_hash {_FROM} WHERE c.key_id = %s', (key_id,))
            row = cur.fetchone()
            return dict(row) if row else None
    finally:
        conn.close()


def place_node(c: dict, tree: rbac.Tree) -> str | None:
    """The tree node a client sits at (None = root; a cluster's folder for a cluster client)."""
    if c['scope_kind'] == 'node':
        return c['node_id']
    if c['scope_kind'] == 'cluster':
        return tree.cluster_folder.get(c['cluster_id'])
    return None


def manages(acc: rbac.Access, c: dict) -> bool:
    """May this reader see and manage the client: api.manage where it sits."""
    return access_db.assignment_in_reach(acc, {'scope_kind': c['scope_kind'], 'node_id': c.get('node_id'),
                                               'cluster_id': c.get('cluster_id')}, 'api.manage')


def client_access(c: dict, tree: rbac.Tree) -> rbac.Access:
    """The rights a client's token carries: its role at its place, limited to what the API may read."""
    perms = rbac.role_perms(c.get('builtin_key'), c.get('role_permissions')) & rbac.API_READABLE
    return rbac.Access([rbac.Grant(perms, c['scope_kind'], node_id=c.get('node_id'), cluster_id=c.get('cluster_id'))], tree)


def role_is_readonly(r: dict) -> bool:
    perms = rbac.role_perms(r.get('builtin_key'), r.get('permissions'))
    return bool(perms) and perms <= rbac.API_READABLE


# ── changes ──────────────────────────────────────────────────────────────────────────────────────────
def _audit_node(scope: dict, tree: rbac.Tree):
    if scope['kind'] == 'node':
        return scope['node_id']
    if scope['kind'] == 'cluster':
        return tree.cluster_folder.get(scope['cluster_id'])
    return None


def _contact(v) -> str:
    return access_db.normalise_email(v)


def _name(v) -> str:
    name = str(v or '').strip()
    if not name or len(name) > 80:
        raise AccessError('a name is required (at most 80 characters)')
    access_db.no_control(name)
    return name


def create(b: dict, scope: dict, role: dict, actor: str, user_id: str | None, tree: rbac.Tree) -> tuple[dict, str, str]:
    """A new client. Returns (row, token, contact confirmation secret). The caller has checked the grant."""
    name = _name(b.get('name'))
    description = str(b.get('description') or '').strip()[:300] or None
    contact = _contact(b.get('contact_email'))
    days = api_tokens.expiry_days(b.get('expiry_days'))
    allow = api_tokens.parse_allowlist(b.get('ip_allowlist'))
    log_calls = bool(b.get('log_calls'))
    vuln_from = b.get('vuln_events_from') or 'critical'
    if vuln_from not in ('critical', 'high'):
        raise AccessError('vuln_events_from must be critical or high')
    key_id, token, token_hash = api_tokens.new_token()
    confirm = api_tokens.new_token()[1]
    conn = _connect()
    try:
        with conn.cursor() as cur:
            try:
                cur.execute('''INSERT INTO config.api_clients
                                 (key_id, token_hash, name, description, scope_kind, node_id, cluster_id, role_id, expires_at,
                                  contact_email, contact_token_hash, contact_token_until, ip_allowlist, log_calls,
                                  vuln_events_from, created_by, created_by_user)
                               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW() + make_interval(days => %s), %s, %s,
                                       NOW() + INTERVAL '7 days', %s, %s, %s, %s, %s)
                               RETURNING client_id::text AS id''',
                            (key_id, token_hash, name, description, scope['kind'], scope.get('node_id'),
                             scope.get('cluster_id'), role['role_id'], days, contact, api_tokens.secret_hash(confirm),
                             allow, log_calls, vuln_from, actor, user_id))
            except psycopg2.errors.UniqueViolation:
                raise AccessError('an API client with this name exists already', 409)
            cid = cur.fetchone()['id']
            access_db.audit(cur, actor, 'api_client.create', name, node_id=_audit_node(scope, tree),
                            detail={'role': role['name'], 'scope': scope['kind'], 'expiry_days': days,
                                    'outside_best_practice': api_tokens.outside_best_practice(days)})
        conn.commit()
    finally:
        conn.close()
    return client(cid), token, confirm


def update(c: dict, b: dict, actor: str, tree: rbac.Tree) -> dict:
    """Name, description, contact (a new one needs confirming again), allowlist, call logging, vulnerability
    events. Place, role and expiry are fixed for a token: change them with a new client (one per integration)."""
    sets, params, changed = [], [], []
    confirm = None
    if 'name' in b:
        sets.append('name = %s'); params.append(_name(b['name'])); changed.append('name')
    if 'description' in b:
        sets.append('description = %s'); params.append(str(b.get('description') or '').strip()[:300] or None)
        changed.append('description')
    if 'contact_email' in b:
        contact = _contact(b['contact_email'])
        if contact != c['contact_email']:
            confirm = api_tokens.new_token()[1]
            sets += ['contact_email = %s', 'contact_verified_at = NULL', 'contact_token_hash = %s',
                     "contact_token_until = NOW() + INTERVAL '7 days'"]
            params += [contact, api_tokens.secret_hash(confirm)]
            changed.append('contact')
    if 'ip_allowlist' in b:
        sets.append('ip_allowlist = %s'); params.append(api_tokens.parse_allowlist(b['ip_allowlist'])); changed.append('ip_allowlist')
    if 'log_calls' in b:
        sets.append('log_calls = %s'); params.append(bool(b['log_calls'])); changed.append('log_calls')
    if 'vuln_events_from' in b:
        if b['vuln_events_from'] not in ('critical', 'high'):
            raise AccessError('vuln_events_from must be critical or high')
        sets.append('vuln_events_from = %s'); params.append(b['vuln_events_from']); changed.append('vuln_events_from')
    if not sets:
        return {'client': c, 'confirm': None}
    conn = _connect()
    try:
        with conn.cursor() as cur:
            try:
                cur.execute(f"UPDATE config.api_clients SET {', '.join(sets)}, updated_at = NOW() WHERE client_id = %s",
                            params + [c['client_id']])
            except psycopg2.errors.UniqueViolation:
                raise AccessError('an API client with this name exists already', 409)
            access_db.audit(cur, actor, 'api_client.update', c['name'], node_id=place_node(c, tree),
                            detail={'changed': changed, **({'log_calls': bool(b['log_calls'])} if 'log_calls' in b else {})})
        conn.commit()
    finally:
        conn.close()
    return {'client': client(c['client_id']), 'confirm': confirm}


def reissue(c: dict, b: dict, actor: str, tree: rbac.Tree) -> tuple[dict, str]:
    """A new token (the old one stops at once) with a new lifetime; also how a disabled client comes back."""
    days = api_tokens.expiry_days(b.get('expiry_days'))
    key_id, token, token_hash = api_tokens.new_token()
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('''UPDATE config.api_clients SET key_id = %s, token_hash = %s, token_issued_at = NOW(),
                                  expires_at = NOW() + make_interval(days => %s), enabled = TRUE, disabled_reason = NULL,
                                  disabled_at = NULL, warned_unused_at = NULL, warned_expiry_at = NULL, updated_at = NOW()
                            WHERE client_id = %s''', (key_id, token_hash, days, c['client_id']))
            access_db.audit(cur, actor, 'api_client.reissue', c['name'], node_id=place_node(c, tree),
                            detail={'expiry_days': days, 'was_enabled': c['enabled'],
                                    'outside_best_practice': api_tokens.outside_best_practice(days)})
        conn.commit()
    finally:
        conn.close()
    return client(c['client_id']), token


def revoke(c: dict, actor: str, tree: rbac.Tree) -> None:
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('''UPDATE config.api_clients SET enabled = FALSE, disabled_reason = 'revoked', disabled_at = NOW(),
                                  updated_at = NOW() WHERE client_id = %s''', (c['client_id'],))
            access_db.audit(cur, actor, 'api_client.revoke', c['name'], node_id=place_node(c, tree))
        conn.commit()
    finally:
        conn.close()


def delete(c: dict, actor: str, tree: rbac.Tree) -> None:
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('DELETE FROM config.api_clients WHERE client_id = %s', (c['client_id'],))
            access_db.audit(cur, actor, 'api_client.delete', c['name'], node_id=place_node(c, tree))
        conn.commit()
    finally:
        conn.close()


def approve_rate(c: dict, peak: int, reason: str, actor: str, tree: rbac.Tree) -> None:
    """Approve regular heavy use up to `peak` calls a minute (warnings stop until 25 % above it)."""
    if not 1 <= peak <= api_tokens.RATE_LIMIT:
        raise AccessError(f'the approved level is between 1 and {api_tokens.RATE_LIMIT} calls a minute')
    reason = str(reason or '').strip()
    if not reason or len(reason) > 300:
        raise AccessError('a reason is required (at most 300 characters)')
    access_db.no_control(reason, 'a reason')
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('''UPDATE config.api_clients SET rate_approved_peak = %s, rate_approved_reason = %s,
                                  rate_approved_at = NOW(), rate_approved_by = %s, rate_flagged_at = NULL, updated_at = NOW()
                            WHERE client_id = %s''', (peak, reason, actor, c['client_id']))
            access_db.audit(cur, actor, 'api_client.rate_approve', c['name'], node_id=place_node(c, tree),
                            detail={'peak_per_minute': peak, 'reason': reason})
        conn.commit()
    finally:
        conn.close()


def new_confirmation(c: dict) -> str:
    """A fresh confirmation link secret for the contact address (resend)."""
    confirm = api_tokens.new_token()[1]
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('''UPDATE config.api_clients SET contact_token_hash = %s, contact_token_until = NOW() + INTERVAL '7 days'
                            WHERE client_id = %s''', (api_tokens.secret_hash(confirm), c['client_id']))
        conn.commit()
    finally:
        conn.close()
    return confirm


def contact_pending(secret: str) -> dict | None:
    """The client a confirmation link belongs to, while it still works (the link page shows its name)."""
    if not secret or len(secret) > 200:
        return None
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('''SELECT name, contact_email FROM config.api_clients
                            WHERE contact_token_hash = %s AND contact_token_until > NOW()''', (api_tokens.secret_hash(secret),))
            row = cur.fetchone()
            return dict(row) if row else None
    finally:
        conn.close()


def confirm_contact(secret: str) -> dict | None:
    """Mark the contact address confirmed by its link. The client row, or None for an unknown or old link."""
    if not secret or len(secret) > 200:
        return None
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('''UPDATE config.api_clients SET contact_verified_at = NOW(), contact_token_hash = NULL,
                                  contact_token_until = NULL
                            WHERE contact_token_hash = %s AND contact_token_until > NOW()
                        RETURNING client_id::text AS id, name, contact_email''', (api_tokens.secret_hash(secret),))
            row = cur.fetchone()
            if row:
                access_db.audit(cur, 'system', 'api_client.contact_confirmed', row['name'], detail={'address': row['contact_email']})
        conn.commit()
        return dict(row) if row else None
    finally:
        conn.close()


# ── the call path ────────────────────────────────────────────────────────────────────────────────────
def token_failures_from(ip: str) -> int:
    """Wrong API tokens from one address in the last 15 minutes (the address limit of the gate)."""
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('''SELECT COUNT(*) AS n FROM config.login_failures WHERE client = %s AND step = 'api_token'
                             AND at > NOW() - INTERVAL '15 minutes' ''', (ip or '',))
            return int(cur.fetchone()['n'])
    finally:
        conn.close()


def count_call(client_id: str) -> int:
    """Count one call in this minute; the minute's calls so far (the rate limit compares it)."""
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('''INSERT INTO config.api_rate (client_id, minute, calls) VALUES (%s, date_trunc('minute', NOW()), 1)
                           ON CONFLICT (client_id, minute) DO UPDATE SET calls = config.api_rate.calls + 1
                           RETURNING calls''', (client_id,))
            n = cur.fetchone()['calls']
        conn.commit()
        return int(n)
    finally:
        conn.close()


def record_call(client_id: str, *, status: int, ip: str, method: str, path: str, duration_ms: int,
                minute_calls: int, log_calls: bool, touch_last_used: bool) -> None:
    """After the answer: the hourly counters, the per-call row when the client is set to it, last used."""
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('''INSERT INTO config.api_usage (client_id, hour, calls, errors, limited, peak_minute, ips)
                           VALUES (%s, date_trunc('hour', NOW()), 1, %s, %s, %s, ARRAY[%s]::text[])
                           ON CONFLICT (client_id, hour) DO UPDATE SET
                             calls = config.api_usage.calls + 1,
                             errors = config.api_usage.errors + EXCLUDED.errors,
                             limited = config.api_usage.limited + EXCLUDED.limited,
                             peak_minute = GREATEST(config.api_usage.peak_minute, EXCLUDED.peak_minute),
                             ips = CASE WHEN %s::text = ANY(config.api_usage.ips) OR cardinality(config.api_usage.ips) >= 20
                                        THEN config.api_usage.ips ELSE config.api_usage.ips || %s::text END''',
                        (client_id, 1 if status >= 400 else 0, 1 if status == 429 else 0, minute_calls, ip, ip, ip))
            if log_calls:
                cur.execute('''INSERT INTO config.api_calls (client_id, method, path, status, ip, duration_ms)
                               VALUES (%s, %s, %s, %s, %s, %s)''', (client_id, method, path[:300], status, ip, duration_ms))
            if touch_last_used:
                cur.execute('''UPDATE config.api_clients SET last_used_at = NOW(), last_used_ip = %s
                                WHERE client_id = %s''', (ip, client_id))
        conn.commit()
    finally:
        conn.close()


def usage(client_id: str, days: int = 7) -> dict:
    """Hourly usage of the last `days` days, and the last per-call rows when the client logs them."""
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('''SELECT hour, calls, errors, limited, peak_minute, ips FROM config.api_usage
                            WHERE client_id = %s AND hour > NOW() - make_interval(days => %s) ORDER BY hour''',
                        (client_id, days))
            hours = [dict(r) for r in cur.fetchall()]
            cur.execute('''SELECT at, method, path, status, ip, duration_ms FROM config.api_calls
                            WHERE client_id = %s ORDER BY at DESC LIMIT 200''', (client_id,))
            calls = [dict(r) for r in cur.fetchall()]
        return {'hours': hours, 'calls': calls}
    finally:
        conn.close()


# ── the periodic pass (api_lifecycle.py) ─────────────────────────────────────────────────────────────
def mark(client_id: str, action: str, name: str) -> None:
    """Store the outcome of one lifecycle action."""
    sql = {
        'expire': "enabled = FALSE, disabled_reason = 'expired', disabled_at = NOW()",
        'disable': "enabled = FALSE, disabled_reason = 'inactive', disabled_at = NOW()",
        'warn_unused': 'warned_unused_at = NOW()',
        'warn_expiry': 'warned_expiry_at = NOW()',
        'flag': 'rate_flagged_at = NOW()',
    }[action]
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f'UPDATE config.api_clients SET {sql} WHERE client_id = %s', (client_id,))
            if action in ('expire', 'disable', 'flag'):
                access_db.audit(cur, 'system', {'expire': 'api_client.expired', 'disable': 'api_client.disabled_inactive',
                                                'flag': 'api_client.rate_flagged'}[action], name)
        conn.commit()
    finally:
        conn.close()


def peaks(client_id: str, days: int) -> list[tuple[datetime, int]]:
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('''SELECT hour, peak_minute FROM config.api_usage
                            WHERE client_id = %s AND hour > NOW() - make_interval(days => %s)''', (client_id, days))
            return [(r['hour'], int(r['peak_minute'])) for r in cur.fetchall()]
    finally:
        conn.close()


def prune() -> None:
    """Retention: rate rows a quarter of an hour, per-call rows 90 days, hourly usage 400 days."""
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM config.api_rate WHERE minute < NOW() - INTERVAL '15 minutes'")
            cur.execute("DELETE FROM config.api_calls WHERE at < NOW() - INTERVAL '90 days'")
            cur.execute("DELETE FROM config.api_usage WHERE hour < NOW() - INTERVAL '400 days'")
        conn.commit()
    finally:
        conn.close()


def creator_address(c: dict) -> str | None:
    """The creator's confirmed address, for the copy of a warning (None when gone or unconfirmed)."""
    if not c.get('created_by_user'):
        return None
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('SELECT username, enabled FROM config.users WHERE user_id = %s', (c['created_by_user'],))
            u = cur.fetchone()
            if not u or not u['enabled'] or '@' not in (u['username'] or ''):
                return None
            return u['username']
    finally:
        conn.close()


def iso(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
    return str(v)
