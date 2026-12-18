"""
push.py — push targets of the public API (plans/PLAN-public-api.md P4): webhooks and syslog servers that get
the event stream (events.log) of their place in the tree, without having to poll /events.

Delivery
  - In order, one target at a time, from a cursor (the last event id handled). A new target starts at the newest
    event: it gets what happens from then on, not the history (that is GET /events?since=start).
  - The same filters as a pull client: the place (a client below the root never gets install-wide access.*
    events), event types or prefixes, a lowest severity, and vuln.high_open only when asked for.
  - A failure retries the same event after 1, 5, 15 and 30 minutes, then every 30 minutes. After 24 hours that
    event is given up (outcome dead, in the delivery log) and the next one goes: one broken event cannot hold
    a target forever. Every attempt is logged (30 days).
  - Every dashboard worker starts the dispatcher; a PostgreSQL advisory lock lets one of them do each pass.
    Passes run every PASS_SECONDS while the public API is switched on.

The formats are in push_format.py.
"""
from __future__ import annotations

import ipaddress
import logging
import secrets
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import psycopg2

import access_db
import push_format as fmt
import rbac
from access_db import AccessError

log = logging.getLogger('dashboard.push')

PASS_SECONDS = 10
LOCK_ID = 987654331
BATCH = 200
TIMEOUT_SECONDS = 10
RETRY_AFTER = (60, 300, 900, 1800)          # then every 30 minutes
GIVE_UP_AFTER = timedelta(hours=24)
GUARD_SECONDS = 5                           # the same read guard as GET /events
DELIVERY_RETENTION_DAYS = 30

_COLUMNS = '''target_id::text AS target_id, name, kind, enabled, url, host, port, tls, tls_verify, format,
              secret_enc IS NOT NULL AS has_secret, scope_kind, node_id::text AS node_id, cluster_id::text AS cluster_id,
              types, min_severity, vuln_events_from, cursor, retry_event, retry_count, retry_first_at, retry_at,
              last_ok_at, last_error, last_error_at, created_by, created_at, updated_at'''


def _connect():
    return access_db._connect()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def retry_delay(count: int) -> int:
    """Seconds before attempt count+1 of the same event (count = failures so far, from 1)."""
    return RETRY_AFTER[min(count, len(RETRY_AFTER)) - 1] if count >= 1 else 0


# ── reads ─────────────────────────────────────────────────────────────────────────────────────────────
def targets() -> list[dict]:
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f'SELECT {_COLUMNS} FROM config.push_targets ORDER BY lower(name)')
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def target(target_id: str) -> dict | None:
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f'SELECT {_COLUMNS} FROM config.push_targets WHERE target_id = %s', (target_id,))
            r = cur.fetchone()
            return dict(r) if r else None
    finally:
        conn.close()


def manages(acc: rbac.Access, t: dict) -> bool:
    return access_db.assignment_in_reach(acc, {'scope_kind': t['scope_kind'], 'node_id': t.get('node_id'),
                                               'cluster_id': t.get('cluster_id')}, 'api.manage')


def deliveries(target_id: str, limit: int = 100) -> list[dict]:
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('''SELECT id, event_id, at, attempt, outcome, status, error, duration_ms
                             FROM config.push_deliveries WHERE target_id = %s ORDER BY id DESC LIMIT %s''',
                        (target_id, limit))
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


# ── changes ───────────────────────────────────────────────────────────────────────────────────────────
def _fields(b: dict, kind: str, partial: dict | None = None) -> dict:
    """The settable fields from a request body, validated. partial: the current row (an update)."""
    cur = partial or {}
    out = {}

    def given(k):
        return k in b or partial is None

    if given('name'):
        name = str(b.get('name') or '').strip()
        if not name or len(name) > 80:
            raise AccessError('a name is required (at most 80 characters)')
        access_db.no_control(name)
        out['name'] = name
    try:
        if kind == 'webhook':
            if given('url'):
                out['url'] = fmt.webhook_url(b.get('url'))
        else:
            if given('host'):
                out['host'] = fmt.syslog_host(b.get('host'))
            if given('tls'):
                out['tls'] = bool(b.get('tls', True))
            if given('port'):
                tls = out.get('tls', cur.get('tls', True))
                out['port'] = fmt.port(b.get('port'), 6514 if tls else 514)
            if given('format'):
                f = b.get('format') or 'json'
                if f not in ('json', 'cef'):
                    raise ValueError('the syslog format is json or cef')
                out['format'] = f
        if given('tls_verify'):
            out['tls_verify'] = bool(b.get('tls_verify', True))
        if given('types'):
            out['types'] = fmt.types(b.get('types'))
    except ValueError as e:
        raise AccessError(str(e))
    if given('min_severity'):
        sev = b.get('min_severity') or 'info'
        if sev not in fmt.SEVERITIES:
            raise AccessError('the lowest severity is critical, warning, notice or info')
        out['min_severity'] = sev
    if given('vuln_events_from'):
        v = b.get('vuln_events_from') or 'critical'
        if v not in ('critical', 'high'):
            raise AccessError('vuln_events_from must be critical or high')
        out['vuln_events_from'] = v
    if 'enabled' in b:
        out['enabled'] = bool(b['enabled'])
    return out


def _new_secret() -> tuple[str, str]:
    import hcm_crypto
    if not hcm_crypto.key_configured():
        raise AccessError('HCM has no secret key (HCM_SECRET_KEY): a webhook secret cannot be stored', 409)
    s = 'whsec_' + secrets.token_urlsafe(32)
    return s, hcm_crypto.encrypt(s)


def _audit_node(scope: dict, tree: rbac.Tree):
    if scope['kind'] == 'node':
        return scope['node_id']
    if scope['kind'] == 'cluster':
        return tree.cluster_folder.get(scope['cluster_id'])
    return None


def create(b: dict, scope: dict, actor: str, tree: rbac.Tree) -> tuple[dict, str | None]:
    """A new target, starting at the newest event. Returns (row, webhook secret shown once or None)."""
    kind = b.get('kind')
    if kind not in ('webhook', 'syslog'):
        raise AccessError('a push target is a webhook or a syslog server')
    f = _fields(b, kind)
    secret, secret_enc = _new_secret() if kind == 'webhook' else (None, None)
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('SELECT COALESCE(MAX(id), 0) AS hi FROM events.log')
            start = cur.fetchone()['hi']
            try:
                cur.execute('''INSERT INTO config.push_targets
                                 (name, kind, url, host, port, tls, tls_verify, format, secret_enc, scope_kind, node_id,
                                  cluster_id, types, min_severity, vuln_events_from, cursor, created_by)
                               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                               RETURNING target_id::text AS id''',
                            (f['name'], kind, f.get('url'), f.get('host'), f.get('port'), f.get('tls', True),
                             f.get('tls_verify', True), f.get('format', 'json'), secret_enc, scope['kind'],
                             scope.get('node_id'), scope.get('cluster_id'), f.get('types', []),
                             f.get('min_severity', 'info'), f.get('vuln_events_from', 'critical'), start, actor))
            except psycopg2.errors.UniqueViolation:
                raise AccessError('a push target with this name exists already', 409)
            tid = cur.fetchone()['id']
            access_db.audit(cur, actor, 'push_target.create', f['name'], node_id=_audit_node(scope, tree),
                            detail={'kind': kind, 'scope': scope['kind']})
        conn.commit()
    finally:
        conn.close()
    return target(tid), secret


def update(t: dict, b: dict, actor: str, tree: rbac.Tree) -> dict:
    f = _fields(b, t['kind'], partial=t)
    if not f:
        return t
    sets = ', '.join(f'{k} = %s' for k in f)
    conn = _connect()
    try:
        with conn.cursor() as cur:
            try:
                cur.execute(f'UPDATE config.push_targets SET {sets}, updated_at = NOW() WHERE target_id = %s',
                            list(f.values()) + [t['target_id']])
            except psycopg2.errors.UniqueViolation:
                raise AccessError('a push target with this name exists already', 409)
            access_db.audit(cur, actor, 'push_target.update', f.get('name', t['name']),
                            node_id=_audit_node({'kind': t['scope_kind'], 'node_id': t['node_id'],
                                                 'cluster_id': t['cluster_id']}, tree),
                            detail={'changed': sorted(f)})
        conn.commit()
    finally:
        conn.close()
    return target(t['target_id'])


def new_secret(t: dict, actor: str) -> str:
    if t['kind'] != 'webhook':
        raise AccessError('only a webhook has a secret')
    secret, enc = _new_secret()
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('UPDATE config.push_targets SET secret_enc = %s, updated_at = NOW() WHERE target_id = %s',
                        (enc, t['target_id']))
            access_db.audit(cur, actor, 'push_target.secret', t['name'])
        conn.commit()
    finally:
        conn.close()
    return secret


def skip(t: dict, actor: str) -> dict:
    """Give up the event being retried now (outcome dead) and go on with the next."""
    if t['retry_event'] is None:
        raise AccessError('nothing is waiting to be retried')
    conn = _connect()
    try:
        with conn.cursor() as cur:
            _give_up(cur, t, 'skipped by ' + (actor or 'an administrator'))
            access_db.audit(cur, actor, 'push_target.skip', t['name'], detail={'event_id': t['retry_event']})
        conn.commit()
    finally:
        conn.close()
    return target(t['target_id'])


def delete(t: dict, actor: str, tree: rbac.Tree) -> None:
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('DELETE FROM config.push_targets WHERE target_id = %s', (t['target_id'],))
            access_db.audit(cur, actor, 'push_target.delete', t['name'],
                            node_id=_audit_node({'kind': t['scope_kind'], 'node_id': t['node_id'],
                                                 'cluster_id': t['cluster_id']}, tree))
        conn.commit()
    finally:
        conn.close()


# ── sending ───────────────────────────────────────────────────────────────────────────────────────────
def _secret(t: dict) -> str:
    import hcm_crypto
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('SELECT secret_enc FROM config.push_targets WHERE target_id = %s', (t['target_id'],))
            r = cur.fetchone()
    finally:
        conn.close()
    return hcm_crypto.decrypt(r['secret_enc']) if r and r['secret_enc'] else ''


def _tls_context(verify: bool) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


class AddressRefused(Exception):
    """A target that resolves to an address HCM does not send to (see check_address)."""


def check_address(host: str, port: int, root_placed: bool) -> str:
    """The IP address to send to, checked at every connection (so a DNS change does not get round it).
    Never loopback, link-local (169.254.169.254: cloud metadata), multicast or unspecified: those are HCM's own
    container or no real receiver. Private addresses (HCM's own Docker services, the management network) only
    for a target placed on the whole installation: an admin lower in the tree must not use HCM to reach or probe
    the MSP's internal network (security review)."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise AddressRefused(f'{host} does not resolve: {e}') from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split('%')[0])
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
            raise AddressRefused(f'{host} resolves to {ip}: HCM does not send to that kind of address')
        if ip.is_private and not root_placed:
            raise AddressRefused(f'{host} resolves to a private address: only a target placed on the whole '
                                 f'installation may use one')
    return infos[0][4][0]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an answer, not a delivery: never follow one (it could point anywhere)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401, ANN001
        return None


def _root_placed(t: dict) -> bool:
    return t.get('scope_kind') == 'root'


def send_webhook(t: dict, event: dict, secret: str) -> tuple[int | None, str | None]:
    """(HTTP status, error) of one call; error None when delivered (2xx). A 3xx is a failed attempt."""
    body, headers = fmt.webhook_request(event, secret, int(time.time()))
    parts = urlsplit(t['url'])
    try:
        check_address(parts.hostname, parts.port or (443 if parts.scheme == 'https' else 80), _root_placed(t))
    except AddressRefused as e:
        return None, str(e)[:300]
    req = urllib.request.Request(t['url'], data=body, headers=headers, method='POST')
    handlers = [_NoRedirect()]
    if t['url'].startswith('https:'):
        handlers.append(urllib.request.HTTPSHandler(context=_tls_context(t.get('tls_verify', True))))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=TIMEOUT_SECONDS) as resp:
            if not 200 <= resp.status < 300:
                return resp.status, f'HTTP {resp.status}'
            return resp.status, None
    except urllib.error.HTTPError as e:
        return e.code, f'HTTP {e.code} {e.reason}'[:300]
    except Exception as e:  # noqa: BLE001 — refused, timeout, TLS, DNS: all a failed attempt
        return None, (str(getattr(e, 'reason', None) or e) or type(e).__name__)[:300]


class SyslogConnection:
    """One TCP (or TLS) connection for a pass to a syslog target."""

    def __init__(self, t: dict):
        ip = check_address(t['host'], int(t['port']), _root_placed(t))
        raw = socket.create_connection((ip, int(t['port'])), timeout=TIMEOUT_SECONDS)
        if t.get('tls'):
            self.sock = _tls_context(t.get('tls_verify', True)).wrap_socket(raw, server_hostname=t['host'])
        else:
            self.sock = raw

    def send(self, frame: bytes) -> None:
        self.sock.sendall(frame)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def _hostname() -> str:
    try:
        import mailer
        base = mailer.link_base()
        if base:
            return urlsplit(base).hostname or socket.gethostname()
    except Exception:  # noqa: BLE001
        pass
    return socket.gethostname()


def _version() -> str:
    h = _helpers.get('h')
    try:
        return (h.hcm_version() if h is not None else '') or ''
    except Exception:  # noqa: BLE001
        return ''


def send_test(t: dict, version: str | None = None) -> dict:
    """Deliver the test message now. {'ok', 'status', 'error'}; logged as test_ok / test_failed."""
    version = _version() if version is None else version
    ev = fmt.test_event(t['name'], _now())
    started = time.monotonic()
    status, err = None, None
    if t['kind'] == 'webhook':
        status, err = send_webhook(t, ev, _secret(t))
    else:
        try:
            conn = SyslogConnection(t)
            try:
                conn.send(fmt.syslog_frame(ev, t['format'], _hostname(), version))
            finally:
                conn.close()
        except Exception as e:  # noqa: BLE001
            err = (str(e) or type(e).__name__)[:300]
    _log(t['target_id'], None, 1, 'test_ok' if err is None else 'test_failed', status, err,
         int((time.monotonic() - started) * 1000))
    return {'ok': err is None, 'status': status, 'error': err}


def _log(target_id, event_id, attempt, outcome, status, error, ms):
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('''INSERT INTO config.push_deliveries (target_id, event_id, attempt, outcome, status, error, duration_ms)
                           VALUES (%s, %s, %s, %s, %s, %s, %s)''', (target_id, event_id, attempt, outcome, status, error, ms))
        conn.commit()
    finally:
        conn.close()


# ── the dispatcher ────────────────────────────────────────────────────────────────────────────────────
def scope_clusters(t: dict, tree: rbac.Tree, cluster_ids: list[str]) -> list[str]:
    if t['scope_kind'] == 'cluster':
        return [t['cluster_id']] if t['cluster_id'] in cluster_ids else []
    if t['scope_kind'] == 'node':
        return [c for c in cluster_ids if tree.cluster_within(c, t['node_id'])]
    return list(cluster_ids)


def wanted(t: dict, row: dict) -> bool:
    """Does the target want this event (its place is already in the query)."""
    if row['type'] == 'vuln.high_open' and t.get('vuln_events_from') != 'high':
        return False
    return fmt.type_matches(row['type'], t.get('types') or []) and fmt.severity_ok(row['severity'], t['min_severity'])


def _pending(t: dict, cids: list[str]) -> list[dict]:
    where = ['e.id > %s', 'e.created_at < NOW() - make_interval(secs => %s)',
             '(e.cluster_id = ANY(%s::uuid[])' + (' OR e.cluster_id IS NULL)' if t['scope_kind'] == 'root' else ')')]
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f'''SELECT e.*, e.cluster_id::text AS cluster_id, e.folder_id::text AS folder_id FROM events.log e
                             WHERE {' AND '.join(where)} ORDER BY e.id LIMIT %s''',
                        (t['cursor'], GUARD_SECONDS, cids, BATCH))
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def _advance(target_id: str, cursor: int, ok: bool) -> None:
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f'''UPDATE config.push_targets SET cursor = GREATEST(cursor, %s), retry_event = NULL, retry_count = 0,
                              retry_first_at = NULL, retry_at = NULL{', last_ok_at = NOW()' if ok else ''}
                            WHERE target_id = %s''', (cursor, target_id))
        conn.commit()
    finally:
        conn.close()


def _give_up(cur, t: dict, why: str) -> None:
    cur.execute('''INSERT INTO config.push_deliveries (target_id, event_id, attempt, outcome, error)
                   VALUES (%s, %s, %s, 'dead', %s)''', (t['target_id'], t['retry_event'], t['retry_count'], why[:300]))
    cur.execute('''UPDATE config.push_targets SET cursor = GREATEST(cursor, %s), retry_event = NULL, retry_count = 0,
                      retry_first_at = NULL, retry_at = NULL WHERE target_id = %s''', (t['retry_event'], t['target_id']))


def _failed(t: dict, event_id: int, status, error: str, now: datetime) -> None:
    """Record a failed attempt; schedule the retry, or give the event up after GIVE_UP_AFTER."""
    same = t.get('retry_event') == event_id
    count = (t['retry_count'] if same else 0) + 1
    first = t['retry_first_at'] if same and t.get('retry_first_at') else now
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute('''INSERT INTO config.push_deliveries (target_id, event_id, attempt, outcome, status, error)
                           VALUES (%s, %s, %s, 'failed', %s, %s)''', (t['target_id'], event_id, count, status, error))
            cur.execute('''UPDATE config.push_targets SET last_error = %s, last_error_at = NOW() WHERE target_id = %s''',
                        (error, t['target_id']))
            if now - first >= GIVE_UP_AFTER:
                _give_up(cur, dict(t, retry_event=event_id, retry_count=count), f'given up after {count} attempts: {error}')
            else:
                cur.execute('''UPDATE config.push_targets SET retry_event = %s, retry_count = %s, retry_first_at = %s,
                                  retry_at = %s WHERE target_id = %s''',
                            (event_id, count, first, now + timedelta(seconds=retry_delay(count)), t['target_id']))
        conn.commit()
    finally:
        conn.close()


def deliver_target(t: dict, cids: list[str], base: str | None, version: str, now: datetime | None = None) -> dict:
    """One pass for one target: send what is pending, in order, until the first failure."""
    from public_api import public_event
    now = now or _now()
    out = {'sent': 0, 'skipped': 0, 'failed': 0}
    if t.get('retry_at') and t['retry_at'] > now:
        return out
    rows = _pending(t, cids)
    if not rows:
        return out
    cursor, ok_any = t['cursor'], False
    secret = _secret(t) if t['kind'] == 'webhook' else ''
    conn = None
    try:
        for r in rows:
            if not wanted(t, r):
                cursor = r['id']
                out['skipped'] += 1
                continue
            ev = public_event(r, base)
            started = time.monotonic()
            status, err = None, None
            if t['kind'] == 'webhook':
                status, err = send_webhook(t, ev, secret)
            else:
                try:
                    if conn is None:
                        conn = SyslogConnection(t)
                    conn.send(fmt.syslog_frame(ev, t['format'], _hostname(), version))
                except Exception as e:  # noqa: BLE001
                    err = (str(e) or type(e).__name__)[:300]
            if err is not None:
                if cursor != t['cursor']:
                    _advance(t['target_id'], cursor, ok_any)
                _failed(t, r['id'], status, err, now)
                out['failed'] += 1
                return out
            if t.get('retry_event') == r['id'] or t['kind'] == 'webhook':
                _log(t['target_id'], r['id'], (t['retry_count'] + 1) if t.get('retry_event') == r['id'] else 1, 'ok',
                     status, None, int((time.monotonic() - started) * 1000))
            cursor, ok_any = r['id'], True
            out['sent'] += 1
    finally:
        if conn is not None:
            conn.close()
    if t['kind'] == 'syslog' and out['sent']:
        _log(t['target_id'], cursor, 1, 'ok', None, f"{out['sent']} message(s) up to this event", None)
    _advance(t['target_id'], cursor, ok_any)
    return out


def prune() -> None:
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f"DELETE FROM config.push_deliveries WHERE at < NOW() - INTERVAL '{DELIVERY_RETENTION_DAYS} days'")
        conn.commit()
    finally:
        conn.close()


_helpers: dict = {}


def run_once() -> None:
    import api_clients_db
    if not api_clients_db.api_enabled():
        return
    lock = _connect()
    try:
        lock.autocommit = True
        with lock.cursor() as cur:
            cur.execute('SELECT pg_try_advisory_lock(%s) AS ok', (LOCK_ID,))
            if not cur.fetchone()['ok']:
                return
        try:
            todo = [t for t in targets() if t['enabled']]
            if not todo:
                return
            h = _helpers['h']
            ids = [c.cluster_id for c in h.enabled_clusters()]
            tree = access_db.load_tree()
            base, version = h.link_base(), h.hcm_version() or ''
            for t in todo:
                try:
                    deliver_target(t, scope_clusters(t, tree, ids), base, version)
                except Exception:  # noqa: BLE001 — one target never stops the others
                    log.warning('push to %s failed', t['name'], exc_info=True)
        finally:
            with lock.cursor() as cur:
                cur.execute('SELECT pg_advisory_unlock(%s)', (LOCK_ID,))
    finally:
        lock.close()


def _loop() -> None:
    time.sleep(PASS_SECONDS)
    while True:
        try:
            run_once()
        except Exception as exc:  # noqa: BLE001 — before migration 067, or a database hiccup
            if not access_db._missing(exc):
                log.warning('push pass failed: %s', exc)
        time.sleep(PASS_SECONDS)


def start(h) -> None:
    _helpers['h'] = h
    threading.Thread(target=_loop, daemon=True, name='hcm-push').start()
