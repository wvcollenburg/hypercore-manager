"""
vuln_mail.py — mails about vulnerability findings (plans/PLAN-vuln-scan.md).

The backup service queues rows in vuln.mail_queue; it does not know the people. A thread here (one per gunicorn
worker; rows are claimed atomically, so each is mailed once) collects them every minute after a short gathering
time, so one night's matches become one mail:

  new       per folder, to the closest admin: how many VMs got new critical or known-exploited findings
  unmuted   to whoever set the mute (the closest admin of the folder when that account cannot be mailed)
  expiring  likewise: their mutes that end within a week
  mitigation  a mitigation a mute relied on no longer holds (service enabled again, rule gone): to whoever set
            the mute and to the folder's closest admin

Counts and a link only, never the findings: a list of what is vulnerable where does not belong in a mailbox.
"""
from __future__ import annotations

import logging
import threading
import time

import access_db
import mailer
import verify_mail

logger = logging.getLogger(__name__)

GATHER_SECONDS = 300
POLL_SECONDS = 60


def claim(conn) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute('''UPDATE vuln.mail_queue SET mail_claimed_at = NOW()
                        WHERE id IN (SELECT id FROM vuln.mail_queue
                                      WHERE mail_claimed_at IS NULL AND created_at < NOW() - make_interval(secs => %s)
                                      ORDER BY id FOR UPDATE SKIP LOCKED)
                    RETURNING id, kind, folder_id::text AS folder_id, cluster_id::text AS cluster_id, recipient, counts''',
                    (GATHER_SECONDS,))
        rows = [dict(r) for r in cur.fetchall()]
    conn.commit()
    return rows


def _record(conn, ids: list[int], result: str, sent: bool) -> None:
    with conn.cursor() as cur:
        cur.execute('UPDATE vuln.mail_queue SET mailed_at = CASE WHEN %s THEN NOW() END, mail_result = %s WHERE id = ANY(%s)',
                    (sent, result[:500], ids))
    conn.commit()


def group(rows: list[dict], mailable: set[str]) -> dict:
    """{(kind, folder_id, recipient or None): [rows]}: 'new' per folder; the others per muter, or per folder when
    the muter cannot be mailed (then the folder's closest admin gets it)."""
    out: dict = {}
    for r in rows:
        who = r.get('recipient') if r['kind'] != 'new' and (r.get('recipient') or '').lower() in mailable else None
        out.setdefault((r['kind'], r.get('folder_id'), who), []).append(r)
    return out


def recipients(kind: str, who: str | None, admins: list[str]) -> list[str]:
    """The muter when there is one (else the closest admins); a lapsed mitigation goes to both, once each."""
    if kind == 'mitigation':
        return list(dict.fromkeys(([who] if who else []) + admins))
    return [who] if who else admins


def compose(kind: str, rows: list[dict], folder_name: str, link: str) -> tuple[str, dict]:
    if kind == 'new':
        c = [r.get('counts') or {} for r in rows]
        return 'vuln_new', {'folder': folder_name, 'vms': sum(x.get('vms', 0) for x in c),
                            'kev': sum(x.get('kev', 0) for x in c), 'critical': sum(x.get('critical', 0) for x in c),
                            'unchecked': sum(x.get('unchecked', 0) for x in c), 'link': link or '-'}
    mail = {'unmuted': 'vuln_unmuted', 'mitigation': 'vuln_mitigation'}.get(kind, 'vuln_expiring')
    return mail, {'folder': folder_name, 'n': len(rows), 'link': link or '-'}


def run_once(conn=None) -> int:
    own = conn is None
    conn = conn or access_db._connect()
    sent = 0
    try:
        try:
            rows = claim(conn)
        except Exception as exc:                        # noqa: BLE001 — before migration 062
            if access_db._missing(exc):
                conn.rollback()
                return 0
            raise
        if not rows:
            return 0
        if not mailer.configured():
            _record(conn, [r['id'] for r in rows], 'mail is not set up', False)
            return 0
        with conn.cursor() as cur:
            cur.execute('SELECT folder_id::text AS id, name FROM config.folders')
            folders = {r['id']: r['name'] for r in cur.fetchall()}
        tree = access_db.load_tree()
        candidates = verify_mail._mailable_candidates()
        mailable = {(u['username'] or '').lower() for u, _ in candidates}
        link = mailer.link_base()
        for (kind, folder_id, who), items in group(rows, mailable).items():
            to = recipients(kind, who, [u['username'] for u in verify_mail.closest_admins(candidates, tree, folder_id)])
            ids = [r['id'] for r in items]
            if not to:
                _record(conn, ids, 'no admin with a confirmed email address above this folder', False)
                continue
            mail_kind, values = compose(kind, items, folders.get(folder_id or '', '') or '(no folder)', link)
            results = []
            for addr in to:
                r = mailer.deliver(addr, mail_kind, 'en', by='system', **values)
                results.append(f"{addr}: {'sent' if r['sent'] else r['error']}")
                sent += 1 if r['sent'] else 0
            _record(conn, ids, '; '.join(results), any(x.endswith(': sent') for x in results))
    finally:
        if own:
            conn.close()
    return sent


def _loop() -> None:
    time.sleep(POLL_SECONDS)
    while True:
        try:
            run_once()
        except Exception:                               # noqa: BLE001 — a database hiccup: next minute
            logger.warning('vulnerability mail pass failed', exc_info=True)
        time.sleep(POLL_SECONDS)


def start() -> None:
    threading.Thread(target=_loop, daemon=True, name='hcm-vuln-mail').start()
