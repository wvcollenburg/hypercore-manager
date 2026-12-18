"""
api_lifecycle.py — the periodic pass for the public API (plans/PLAN-public-api.md 4.2, spec 3.13):

  - API clients: expired tokens and 90 days without a call disable the client; 14 days without a call and an
    expiry within 14 days send a warning; regular use above the flag level flags the client and mails it.
    Mails go to the client's contact address once it is confirmed, with a copy to whoever created the client.
  - access.login_failures events: five or more failed sign-ins (UI or API token) from one address within ten
    minutes open an event per address; it resolves after an hour without failures.
  - the state-based events (event_sources): clusters and backups every pass, vulnerabilities and capacity
    every fifth.
  - retention of the usage tables and the event log.

The client and event passes run only while the API is switched on: no mails about an API that is off, and no
load for an install that does not use it. Retention always runs.

Every dashboard worker starts the loop; a PostgreSQL advisory lock lets one of them do each pass.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone

import access_db
import api_clients_db as db
import api_tokens

log = logging.getLogger('dashboard.api_lifecycle')

POLL_SECONDS = 60
SLOW_EVERY = 5                    # vulnerabilities and capacity: every fifth pass (they change a few times a day)
LOCK_ID = 987654330
LOGIN_FAILURES = 5                # in LOGIN_WINDOW from one address: an access.login_failures event
LOGIN_WINDOW_MINUTES = 10
LOGIN_QUIET_MINUTES = 60          # without a failure: resolved
EVENT_RETENTION_DAYS = 90

_COPY = {'en': ', with a copy to the person who created it'}


def _events():
    from hcm_events import Events
    return Events(access_db._connect)


def _mail(c: dict, kind: str, **values) -> None:
    """The warning to the confirmed contact address, and a copy to the creator."""
    import mailer
    link = mailer.link_base() or ''
    creator = db.creator_address(c)
    to = []
    if c.get('contact_verified_at'):
        to.append(c['contact_email'])
    if creator and creator.lower() not in [t.lower() for t in to]:
        to.append(creator)
    for addr in to:
        mailer.deliver(addr, kind, 'en', by='system', name=c['name'], link=link,
                       copy=_COPY['en'] if creator else '', **values)


def clients_pass(now: datetime | None = None, api_on_since: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    done = {'expire': 0, 'disable': 0, 'warn_unused': 0, 'warn_expiry': 0, 'flag': 0}
    for c in db.clients():
        for action in api_tokens.lifecycle_actions(c, now, api_on_since):
            db.mark(c['client_id'], action, c['name'])
            done[action] += 1
            quiet = max(x for x in (c.get('last_used_at'), c.get('token_issued_at'), api_on_since) if x is not None)
            if action == 'expire':
                _mail(c, 'api_expired', date=c['expires_at'].date().isoformat())
            elif action == 'disable':
                _mail(c, 'api_disabled', days=(now - quiet).days)
            elif action == 'warn_unused':
                _mail(c, 'api_unused', days=(now - quiet).days, disable_days=api_tokens.UNUSED_DISABLE_DAYS,
                      last=db.iso(c['last_used_at']) or 'never')
            elif action == 'warn_expiry':
                _mail(c, 'api_expiring', date=c['expires_at'].date().isoformat())
        if c['enabled'] and c.get('rate_flagged_at') is None:
            hours = db.peaks(c['client_id'], api_tokens.FLAG_WINDOW_DAYS)
            if api_tokens.heavy_use(hours, c.get('rate_approved_peak'), now):
                db.mark(c['client_id'], 'flag', c['name'])
                done['flag'] += 1
                level = api_tokens.flag_level(c.get('rate_approved_peak'))
                n = len({h for h, p in hours if p > level})
                _mail(c, 'api_rate', level=level, hours=n, limit=api_tokens.RATE_LIMIT)
    return done


def login_failures_pass() -> tuple[int, int]:
    """Open an access.login_failures event per address with LOGIN_FAILURES or more failures in the window;
    resolve the ones quiet for LOGIN_QUIET_MINUTES."""
    conn = access_db._connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f'''SELECT client, COUNT(*) AS n, array_agg(DISTINCT login) AS logins,
                                   bool_or(step = 'api_token') AS api, bool_or(step <> 'api_token') AS ui
                              FROM config.login_failures
                             WHERE at > NOW() - INTERVAL '{LOGIN_WINDOW_MINUTES} minutes' AND client <> ''
                             GROUP BY client HAVING COUNT(*) >= %s''', (LOGIN_FAILURES,))
            hot = [dict(r) for r in cur.fetchall()]
            cur.execute(f'''SELECT DISTINCT client FROM config.login_failures
                             WHERE at > NOW() - INTERVAL '{LOGIN_QUIET_MINUTES} minutes' AND client <> '' ''')
            recent = {r['client'] for r in cur.fetchall()}
    finally:
        conn.close()
    ev = _events()
    opened = 0
    for r in hot:
        names = sorted(x for x in r['logins'] if not x.startswith('api:'))[:20]
        via = 'ui' if r['ui'] and not r['api'] else 'api' if r['api'] and not r['ui'] else 'ui+api'
        opened += 1 if ev.open('access.login_failures', f"login:{r['client']}", 'warning',
                               f"{r['n']} failed sign-ins from {r['client']} within {LOGIN_WINDOW_MINUTES} minutes",
                               link='/', data={'ip': r['client'], 'failures': int(r['n']),
                                                       'window_seconds': LOGIN_WINDOW_MINUTES * 60,
                                                       'usernames': names, 'via': via}) else 0
    # still open, but quiet for an hour: resolved
    keys = {f'login:{ip}': {} for ip in recent}
    resolved = 0
    conn = access_db._connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT dedup_key FROM events.open WHERE type = 'access.login_failures'")
            open_keys = [r['dedup_key'] for r in cur.fetchall()]
    finally:
        conn.close()
    for k in open_keys:
        if k not in keys:
            resolved += 1 if ev.resolve(k, f"No failed sign-ins from {k[6:]} for {LOGIN_QUIET_MINUTES} minutes") else 0
    return opened, resolved


def prune_events() -> None:
    conn = access_db._connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f"DELETE FROM events.log WHERE created_at < NOW() - INTERVAL '{EVENT_RETENTION_DAYS} days'")
        conn.commit()
    finally:
        conn.close()


_helpers: dict = {}
_passes = {'n': 0}


def _steps(slow: bool) -> list:
    """What this pass does: retention always; clients and events only while the API is on."""
    import push
    steps = [db.prune, prune_events, push.prune]
    try:
        s = db.settings()
    except Exception as exc:  # noqa: BLE001 — before migration 067
        if not access_db._missing(exc):
            log.warning('public API settings unreadable: %s', exc)
        return steps
    if not s.get('enabled'):
        return steps
    on_since = s.get('enabled_at')
    steps = [lambda: clients_pass(api_on_since=on_since), login_failures_pass] + steps
    h, pub = _helpers.get('h'), _helpers.get('pub')
    if h is not None and pub is not None:
        import event_sources as src
        steps += [lambda: src.cluster_pass(_events(), h, pub), lambda: src.backup_pass(_events(), h)]
        if slow:
            steps += [lambda: src.vuln_pass(_events(), h), lambda: src.capacity_pass(_events(), h)]
    return steps


def run_once() -> None:
    conn = access_db._connect()
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute('SELECT pg_try_advisory_lock(%s) AS ok', (LOCK_ID,))
            if not cur.fetchone()['ok']:
                return                                 # another worker does this pass
        try:
            slow = _passes['n'] % SLOW_EVERY == 0
            _passes['n'] += 1
            for step in _steps(slow):
                try:
                    step()
                except Exception as exc:  # noqa: BLE001 — before migration 067, a module down, a database hiccup
                    if not access_db._missing(exc):
                        log.warning('public API pass failed: %s', exc)
        finally:
            with conn.cursor() as cur:
                cur.execute('SELECT pg_advisory_unlock(%s)', (LOCK_ID,))
    finally:
        conn.close()


def _loop() -> None:
    time.sleep(POLL_SECONDS)
    while True:
        try:
            run_once()
        except Exception:  # noqa: BLE001
            log.warning('public API pass failed', exc_info=True)
        time.sleep(POLL_SECONDS)


def start(h=None, pub=None) -> None:
    """h: the dashboard's helpers (as public_api gets them); pub: what public_api.register returned."""
    _helpers.update(h=h, pub=pub)
    threading.Thread(target=_loop, daemon=True, name='hcm-public-api').start()
