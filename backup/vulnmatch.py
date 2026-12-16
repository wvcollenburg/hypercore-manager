"""
vulnmatch.py — vulnerability scan, phase 3: matching stored inventories against the scanner service.

The scanner (its own container, no database access, no credentials) keeps the vulnerability data fresh; this
module sends it each VM's newest inventory and stores what comes back (db.apply_match). A VM is matched again
when it has a newer inventory, or when the scanner's data is newer than its last match and that match is older
than REMATCH_AFTER (the sources refresh at different times of day: one re-match a day is enough), or right
away when the last match was incomplete.

Runs from the scheduler ('vuln-match', every few minutes) and right after a scan read a new inventory (kick).
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import db
import mitigations

log = logging.getLogger('backup.vulnmatch')

SCANNER_URL = os.environ.get('SCANNER_URL', 'http://scanner:8085').rstrip('/')
REMATCH_AFTER = timedelta(hours=20)
TICK_BUDGET = 240                           # seconds of matching per tick; the rest waits for the next one
MATCH_TIMEOUT = 1200
_running = threading.Lock()


class ScannerError(Exception):
    pass


def _call(method: str, path: str, body: dict | None = None, timeout: float = 15) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    rq = urllib.request.Request(f'{SCANNER_URL}{path}', data=data, method=method,
                                headers={'Content-Type': 'application/json'} if data else {})
    try:
        with urllib.request.urlopen(rq, timeout=timeout) as r:          # noqa: S310 — internal service
            return json.loads(r.read() or b'{}')
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read() or b'{}').get('error')
        except ValueError:
            msg = None
        raise ScannerError(msg or f'scanner answered {e.code}') from None
    except (OSError, ValueError) as e:
        raise ScannerError(f'scanner unreachable: {e}') from None


def status() -> dict | None:
    """The scanner's sources, or None when it is not running (it is optional, like the backup module itself)."""
    try:
        return _call('GET', '/status', timeout=5)
    except ScannerError:
        return None


def unchecked_recent() -> dict | None:
    """Recent known-exploited CVEs no source checks ({days, entries}), or None when the scanner is not running."""
    try:
        return _call('GET', '/unchecked', timeout=20)
    except ScannerError:
        return None


def refresh(sources: list[str] | None = None) -> dict:
    return _call('POST', '/refresh', {'sources': sources} if sources else None)


def due(rows: list[dict], data_version: float | None, now: datetime | None = None) -> list[dict]:
    """The VMs to match now: never matched, a newer inventory, or newer data and an old enough match."""
    now = now or datetime.now(timezone.utc)
    out = []
    for r in rows:
        if r['matched_inventory'] is None or r['matched_inventory'] != r['inventory_id']:
            out.append(r)
        elif data_version and (r['data_version'] or 0) < data_version and \
                (r['error'] or r['matched_at'] is None or now - r['matched_at'] >= REMATCH_AFTER):
            # an incomplete match (data not downloaded yet) is repeated as soon as there is newer data
            out.append(r)
    # new inventories first, then the longest-unmatched
    return sorted(out, key=lambda r: (r['matched_inventory'] == r['inventory_id'],
                                      r['matched_at'] or datetime.min.replace(tzinfo=timezone.utc)))


def match_one(row: dict) -> dict | None:
    inv = db.get_inventory(row['inventory_id'])
    if not inv:
        return None
    try:
        result = _call('POST', '/match', {'inventory': inv['data']}, timeout=MATCH_TIMEOUT)
    except ScannerError as e:
        db.match_failed(row['cluster_id'], row['vm_uuid'], row.get('vm_name'), row['inventory_id'], str(e))
        log.warning('match of %s failed: %s', row.get('vm_name') or row['vm_uuid'], e)
        return None
    # a system the scanner could not match completely (data not downloaded yet, Grype failed) must not close
    # the findings it had before: they are only marked fixed by a complete match
    complete = not any(s.get('not_ready') or s.get('error') for s in result.get('systems') or [])
    changes = db.apply_match(row['cluster_id'], row['vm_uuid'], row.get('vm_name'), row['inventory_id'], result, complete,
                             row.get('tags'))
    log.info('matched %s: %d findings (%d new, %d fixed, %d reopened)%s in %.1fs', row.get('vm_name') or row['vm_uuid'],
             len(result.get('findings') or []), len(changes['new']) - changes['reopened'], changes['fixed'],
             changes['reopened'], f", {len(changes['unmuted'])} unmuted" if changes['unmuted'] else '',
             result.get('duration_s') or 0)
    for d in changes['unmuted']:
        _audit_unmute(d)
        _mail('unmuted', d['cluster_id'], {'cve': d['cve'], 'product': d['product'], 'reason': d['end_reason'],
                                           'vm': row.get('vm_name')}, d.get('created_by'))
    # a VM's first match finds everything new: no mail for its findings then, but a known-exploited CVE the scan
    # cannot check (NemesIIS on .NET Framework) is mailed even then, it is the one thing nothing else would show
    urgent = [] if changes.get('first') else [
        f for f in changes['new'] if (f.get('kev') or f.get('exploited') or f.get('severity') == 'critical')
        and not db.is_muted(row['cluster_id'], row['vm_uuid'], f['cve'], f['package'])]
    unchecked_new = changes.get('unchecked_new') or []
    if urgent or unchecked_new:
        _mail('new', row['cluster_id'], {'vms': 1, 'kev': sum(1 for f in urgent if f.get('kev') or f.get('exploited')),
                                         'critical': sum(1 for f in urgent if f.get('severity') == 'critical'),
                                         'unchecked': len(unchecked_new)})
    return changes


def _mail(kind: str, cluster_id: str, counts: dict, recipient: str | None = None) -> None:
    try:
        db.queue_vuln_mail(kind, cluster_id, counts, recipient)
    except Exception:                                                  # noqa: BLE001 — a mail is never worth a failed match
        log.warning('queueing a %s mail failed', kind, exc_info=True)


def _audit_unmute(d: dict) -> None:
    try:
        db.audit('vuln.unmute', 'hcm', {'decision': d['id'], 'cve': d['cve'], 'product': d['product'], 'reason': d['end_reason']},
                 cluster_id=d['cluster_id'])
    except Exception:                                                  # noqa: BLE001 — the audit trail is best effort here
        log.debug('audit of an automatic unmute failed', exc_info=True)


def verify_mitigations() -> int:
    """Every mute with mitigation checks against its VM's newest read. A check that does not hold lifts the mute only
    when that read was made after the mute was set: a fix the admin just made is not undone by an older read.
    Returns how many mutes were lifted."""
    lifted = 0
    for d in db.mutes_with_checks():
        if not d.get('inventory_id'):
            continue
        inv = db.get_inventory(d['inventory_id'])
        holds, detail = mitigations.evaluate(d['checks'] or [], (inv or {}).get('data') or {}, d.get('check_results'))
        read_at = d.get('read_at')
        if holds is False and read_at and d.get('created_at') and read_at > d['created_at']:
            if db.end_mitigation(d['id'], detail, read_at):
                lifted += 1
                _audit_unmute(dict(d, end_reason='mitigation'))
                _mail('mitigation', d['cluster_id'], {'cve': d['cve'], 'product': d['product'], 'vm': d.get('vm_name')},
                      d.get('created_by'))
            continue
        state = 'holds' if holds else 'unknown' if holds is None else 'pending'
        if state != d.get('verify_state') or read_at != d.get('verified_at'):
            db.set_verify(d['id'], state, detail, read_at)
    return lifted


def tick(budget: float = TICK_BUDGET) -> dict:
    """One round: expire mutes, then match what is due within the time budget. Never runs twice at once."""
    if not _running.acquire(blocking=False):
        return {'skipped': 'running'}
    try:
        for d in db.expire_decisions():
            d['end_reason'] = 'expired'
            _audit_unmute(d)
        try:
            verify_mitigations()
        except Exception:                                              # noqa: BLE001 — never worth the matching round
            log.warning('verifying mitigations failed', exc_info=True)
        for d in db.decisions_to_remind():
            _mail('expiring', d['cluster_id'], {'cve': d['cve'], 'product': d['product'],
                                                'until': d['expires_at'].isoformat() if d.get('expires_at') else None},
                  d.get('created_by'))
        st = status()
        if st is None:
            return {'skipped': 'scanner not running'}
        todo = due(db.latest_inventories(), st.get('data_version'))
        done, t0 = 0, time.monotonic()
        for row in todo:
            if time.monotonic() - t0 > budget:
                break
            match_one(row)
            done += 1
        return {'matched': done, 'waiting': len(todo) - done}
    finally:
        _running.release()


def kick() -> None:
    """Match soon, without making the caller (a scan, a backup run) wait for it."""
    if _running.locked():
        return
    threading.Thread(target=tick, daemon=True, name='vuln-match').start()
