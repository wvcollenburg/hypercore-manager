"""
hcm_events.py — writes the public API's event stream (plans/SPEC-public-api-v1.md 3.13, table events.log).

Shared by every service that notices something (copied into each by tools/sync_shared.py). The rules:
  - append-only: a solved problem is a new 'resolved' event with the same dedup_key;
  - one open problem per dedup_key (events.open): opening it again writes nothing, unless it got worse
    (a higher severity), which writes a new 'open' event;
  - resolving a key that is not open writes nothing.
Writing an event must never break the work that noticed it: every call uses its own short transaction on its
own connection (so the 5-second read guard holds), and swallows and logs a failure (before migration 067,
or the database is down).

    from hcm_events import Events
    ev = Events(connect)                      # connect(): a new psycopg2 connection (RealDictCursor or not)
    ev.open('backup.failed', 'backup:<c>:<vm>', 'critical', 'Backup of app01 failed', cluster_id=c, vm_uuid=vm)
    ev.resolve('backup:<c>:<vm>', 'Backup of app01 succeeded again')
    ev.note('access.changed', 'info', 'Role updated', data={'action': 'role.update'})
    ev.reconcile('cluster.condition', '<c>:cond:', {key: spec, ...})   # state-based sources
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Callable, Optional

log = logging.getLogger('hcm.events')

SEVERITIES = ('critical', 'warning', 'notice', 'info')
_RANK = {s: i for i, s in enumerate(SEVERITIES)}          # lower is worse


def worse(a: str, b: str) -> bool:
    """Is severity a worse than b."""
    return _RANK.get(a, 9) < _RANK.get(b, 9)


class Events:
    def __init__(self, connect: Callable[[], Any]):
        self._connect = connect

    # -- the three ways to write --------------------------------------------------------------------
    def open(self, type_: str, dedup_key: str, severity: str, title: str, **kw) -> bool:
        """A problem starts (or got worse). True when an event was written."""
        return self._run(lambda cur: self._open(cur, type_, dedup_key, severity, title, **kw))

    def resolve(self, dedup_key: str, title: Optional[str] = None, **kw) -> bool:
        """The problem under dedup_key is solved. True when it was open (and a 'resolved' event was written)."""
        return self._run(lambda cur: self._resolve(cur, dedup_key, title, **kw))

    def note(self, type_: str, severity: str, title: str, **kw) -> bool:
        """A one-off fact without a follow-up (state 'none')."""
        return self._run(lambda cur: self._insert(cur, type_, 'none', severity, None, title, **kw) is not None)

    def reconcile(self, type_: str, prefix: str, now_open: dict, resolve_title: Optional[Callable[[dict], str]] = None,
                  resolve_data: Optional[Callable[[str], Optional[dict]]] = None) -> tuple[int, int]:
        """For a source that knows the full current state: every key in now_open ({dedup_key: {'severity', 'title',
        ...kw}}) is opened (or worsened), every open key of `type_` starting with `prefix` that is not in it is
        resolved, with resolve_title(open row) as its title and resolve_data(key) merged into its data.
        Keys already open at the same or a worse severity cost nothing. Returns (opened, resolved)."""
        def work(cur):
            cur.execute('SELECT dedup_key, severity, title, data, cluster_id::text AS cluster_id, vm_uuid FROM events.open '
                        'WHERE type = %s AND dedup_key LIKE %s', (type_, prefix.replace('%', r'\%') + '%'))
            have = {_row(r, 0, 'dedup_key'): r for r in cur.fetchall()}
            opened = resolved = 0
            for key, spec in now_open.items():
                if not key.startswith(prefix):
                    raise ValueError(f'{key} is outside {prefix}')
                spec = dict(spec)
                sev, title = spec.pop('severity'), spec.pop('title')
                if key in have and not worse(sev, _row(have[key], 1, 'severity')):
                    continue
                opened += 1 if self._open(cur, type_, key, sev, title, **spec) else 0
            for key, r in have.items():
                if key in now_open:
                    continue
                t = resolve_title(dict(r) if isinstance(r, dict) else {}) if resolve_title else None
                d = resolve_data(key) if resolve_data else None
                resolved += 1 if self._resolve(cur, key, t, data=d) else 0
            return opened, resolved
        out = self._run(work)
        return out if isinstance(out, tuple) else (0, 0)

    # -- internals ----------------------------------------------------------------------------------
    def _run(self, work):
        conn = None
        try:
            conn = self._connect()
            with conn.cursor() as cur:
                out = work(cur)
            conn.commit()
            return out
        except Exception as exc:  # noqa: BLE001 — an event must never break the work that noticed it
            log.warning('event not written: %s', exc)
            try:
                if conn is not None:
                    conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            return False
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass

    def _open(self, cur, type_, dedup_key, severity, title, **kw) -> bool:
        if severity not in _RANK:
            severity = 'warning'
        cur.execute('SELECT severity FROM events.open WHERE dedup_key = %s FOR UPDATE', (dedup_key,))
        row = cur.fetchone()
        if row is not None and not worse(severity, _row(row, 0, 'severity')):
            return False
        eid = self._insert(cur, type_, 'open', severity, dedup_key, title, **kw)
        cur.execute('''INSERT INTO events.open (dedup_key, type, severity, cluster_id, vm_uuid, event_id, title, data)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (dedup_key) DO UPDATE SET severity = EXCLUDED.severity, event_id = EXCLUDED.event_id,
                         title = EXCLUDED.title, data = EXCLUDED.data''',
                    (dedup_key, type_, severity, kw.get('cluster_id'), kw.get('vm_uuid'), eid, title,
                     json.dumps(kw.get('data')) if kw.get('data') is not None else None))
        return True

    def _resolve(self, cur, dedup_key, title=None, **kw) -> bool:
        cur.execute('''DELETE FROM events.open WHERE dedup_key = %s
                       RETURNING type, severity, cluster_id::text AS cluster_id, vm_uuid, title, data''', (dedup_key,))
        row = cur.fetchone()
        if row is None:
            return False
        get = (lambda k, i: row[k]) if isinstance(row, dict) else (lambda k, i: row[i])
        data = kw.pop('data', None)
        old = get('data', 5)
        if isinstance(old, str):
            try:
                old = json.loads(old)
            except ValueError:
                old = None
        merged = dict(old or {}, **(data or {}))
        kw.setdefault('cluster_id', get('cluster_id', 2))
        kw.setdefault('vm_uuid', get('vm_uuid', 3))
        self._insert(cur, get('type', 0), 'resolved', get('severity', 1), dedup_key,
                     title or f"Resolved: {get('title', 4) or dedup_key}", data=merged or None, **kw)
        return True

    def _insert(self, cur, type_, state, severity, dedup_key, title, *, cluster_id=None, folder_id=None, vm_uuid=None,
                node_uuid=None, detail=None, link=None, data=None, at: Optional[datetime] = None):
        if folder_id is None and cluster_id:
            cur.execute('SELECT folder_id::text AS f FROM config.clusters WHERE cluster_id = %s', (cluster_id,))
            r = cur.fetchone()
            folder_id = _row(r, 0, 'f') if r else None
        cur.execute('''INSERT INTO events.log (at, type, state, severity, dedup_key, cluster_id, folder_id, vm_uuid,
                                               node_uuid, title, detail, link, data)
                       VALUES (COALESCE(%s, clock_timestamp()), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                       RETURNING id''',
                    (at, type_, state, severity, dedup_key, cluster_id, folder_id, vm_uuid, node_uuid,
                     (title or '')[:300], (detail or None) and str(detail)[:2000], link,
                     json.dumps(data) if data is not None else None))
        return _row(cur.fetchone(), 0, 'id')


def _row(r, i, k):
    """A value from a tuple row or a dict row (services use either cursor)."""
    if r is None:
        return None
    return r[k] if isinstance(r, dict) else r[i]
