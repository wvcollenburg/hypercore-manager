"""
public_feed.py — vulnerability data for the dashboard's public API (plans/SPEC-public-api-v1.md 3.10, 3.11).

The dashboard decides who may see which clusters; this only reads what it is asked for. Counts leave muted
findings out (like the dashboard's own views), and nothing here carries a person: no notes, no reason texts,
no names of who decided.
"""
from __future__ import annotations

from datetime import datetime, timezone

import db

SEVERITIES = ('critical', 'high', 'medium', 'low', 'negligible', 'unknown')

# the newest active decision covering a finding `f` (a mute wins over an ack)
_DECISION = '''LEFT JOIN LATERAL (
    SELECT d.kind, d.reason, d.due_date, d.expires_at FROM vuln.decisions d
     WHERE d.ended_at IS NULL AND d.cve = f.cve AND d.product = f.product AND (d.kind = 'ack' OR d.expires_at > NOW())
       AND ((d.scope = 'vm' AND d.cluster_id = f.cluster_id AND d.vm_uuid = f.vm_uuid)
         OR (d.scope = 'tag' AND d.cluster_id = f.cluster_id AND d.tag = ANY(COALESCE((SELECT t.tags FROM vuln.vm_status t
                    WHERE t.cluster_id = f.cluster_id AND t.vm_uuid = f.vm_uuid), '{}')))
         OR (d.scope = 'cluster' AND d.cluster_id = f.cluster_id)
         OR (d.scope = 'folder' AND d.folder_id = (SELECT c.folder_id FROM config.clusters c WHERE c.cluster_id = f.cluster_id)))
     ORDER BY (d.kind = 'mute') DESC, d.id DESC LIMIT 1) dec ON TRUE'''


def systems(raw) -> list[dict]:
    out = []
    for s in raw or []:
        os_ = s.get('os') or {}
        eol = s.get('eol') or {}
        out.append({'os': os_.get('PRETTY_NAME') or os_.get('NAME') or s.get('kind'),
                    'end_of_support': eol.get('eol') or eol.get('support'),
                    'out_of_support': eol.get('status') == 'eol',
                    'latest_update': s.get('latest_update')})
    return out


def summary(cluster_ids: list[str], vm_uuid: str | None = None) -> list[dict]:
    if not cluster_ids:
        return []
    vm_clause = ' AND f.vm_uuid = %s' if vm_uuid else ''
    params: list = [cluster_ids] + ([vm_uuid] if vm_uuid else [])
    counts = {}
    # MATERIALIZED: the mute check runs once per finding. Inlined, PostgreSQL repeated it in each of the eight
    # FILTERs below (measured on 317k open findings: 6.4 s inlined, 1.7 s materialized, with migration 068's index).
    for r in db._all(f'''
            WITH x AS MATERIALIZED (SELECT f.cluster_id, f.vm_uuid, f.severity, f.kev, {db._MUTED} AS muted, {db._ACKED} AS acked
                         FROM vuln.findings f WHERE f.cluster_id = ANY(%s::uuid[]) AND f.state <> 'fixed'{vm_clause})
            SELECT cluster_id::text AS cluster_id, vm_uuid,
                   COUNT(*) FILTER (WHERE NOT muted AND kev) AS known_exploited,
                   COUNT(*) FILTER (WHERE NOT muted AND severity = 'critical') AS critical,
                   COUNT(*) FILTER (WHERE NOT muted AND severity = 'high') AS high,
                   COUNT(*) FILTER (WHERE NOT muted AND severity = 'medium') AS medium,
                   COUNT(*) FILTER (WHERE NOT muted AND severity = 'low') AS low,
                   COUNT(*) FILTER (WHERE NOT muted AND severity NOT IN ('critical', 'high', 'medium', 'low')) AS unknown,
                   COUNT(*) FILTER (WHERE muted) AS muted,
                   COUNT(*) FILTER (WHERE acked AND NOT muted) AS acknowledged
              FROM x GROUP BY 1, 2''', tuple(params)):
        counts[(r['cluster_id'], r['vm_uuid'])] = r
    status = {}
    st_clause = ' AND vm_uuid = %s' if vm_uuid else ''
    for r in db._all(f'''SELECT cluster_id::text AS cluster_id, vm_uuid, vm_name, systems, counts, matched_at, error
                           FROM vuln.vm_status WHERE cluster_id = ANY(%s::uuid[]){st_clause}''', tuple(params)):
        status[(r['cluster_id'], r['vm_uuid'])] = r
    scans = db.last_scans(cluster_ids)
    latest = {}
    for r in db._all(f'''SELECT DISTINCT ON (cluster_id, vm_uuid) cluster_id::text AS cluster_id, vm_uuid, vm_name, status
                           FROM vuln.scans WHERE cluster_id = ANY(%s::uuid[]){st_clause}
                          ORDER BY cluster_id, vm_uuid, id DESC''', tuple(params)):
        latest[(r['cluster_id'], r['vm_uuid'])] = r
    out = []
    for key in sorted(set(status) | set(latest) | set(counts)):
        if vm_uuid and key[1] != vm_uuid:
            continue
        st, c, sc, la = status.get(key), counts.get(key), scans.get(key) or {}, latest.get(key)
        matched = st is not None and not st.get('error')
        out.append({
            'cluster_id': key[0], 'vm_uuid': key[1],
            'vm_name': (st or {}).get('vm_name') or (la or {}).get('vm_name'),
            'last_scan': _iso(sc.get('read')),
            'scan_status': (la or {}).get('status') or ('never' if not st else 'ok'),
            'open': ({k: int((c or {}).get(k) or 0) for k in ('known_exploited', 'critical', 'high', 'medium', 'low', 'unknown')}
                     if matched else None),
            'muted': int((c or {}).get('muted') or 0), 'acknowledged': int((c or {}).get('acknowledged') or 0),
            'systems': systems((st or {}).get('systems')) if st else None,
            'apps_outdated': ((st or {}).get('counts') or {}).get('apps_outdated') if st else None,
        })
    return out


def _fix(f: dict) -> dict | None:
    if f.get('kb'):
        return {'kb': f['kb'], 'fixed_in': f.get('fixed_in'), 'text': f"Install {f['kb']}"}
    if f.get('fixed_in'):
        return {'kb': None, 'fixed_in': f['fixed_in'], 'text': f"Update {f['product']} to {f['fixed_in']}"}
    return None


def findings(cluster_ids: list[str], *, vms=(), severity=(), kev=None, states=('open',), after=None, limit=500,
             guard_seconds=5) -> tuple[list[dict], int | None]:
    """Findings in change order after the cursor `after` (a change_seq). Returns (rows, the last change_seq)."""
    if not cluster_ids:
        return [], after
    where = ['f.cluster_id = ANY(%s::uuid[])', "COALESCE(f.changed_at, 'epoch') < NOW() - make_interval(secs => %s)"]
    params: list = [cluster_ids, guard_seconds]
    db_states = []
    if 'open' in states:
        db_states += ['open', 'reopened']
    if 'fixed' in states:
        db_states += ['fixed']
    where.append('f.state = ANY(%s)'); params.append(db_states)
    if after is not None:
        where.append('f.change_seq > %s'); params.append(int(after))
    if vms:
        where.append('f.vm_uuid = ANY(%s)'); params.append(list(vms))
    if severity:
        where.append('f.severity = ANY(%s)'); params.append(list(severity))
    if kev is not None:
        where.append('f.kev = %s'); params.append(bool(kev))
    params.append(int(limit))
    rows = db._all(f'''SELECT f.*, f.cluster_id::text AS cluster_id, st.vm_name, dec.kind AS d_kind, dec.reason AS d_reason,
                              dec.due_date AS d_due, dec.expires_at AS d_expires
                         FROM vuln.findings f
                         LEFT JOIN vuln.vm_status st ON st.cluster_id = f.cluster_id AND st.vm_uuid = f.vm_uuid
                         {_DECISION}
                        WHERE {' AND '.join(where)}
                        ORDER BY f.change_seq LIMIT %s''', tuple(params))
    out = []
    for f in rows:
        out.append({
            'finding_id': f"{f['cluster_id']}:{f['vm_uuid']}:{f['cve']}:{f['product']}",
            'cluster_id': f['cluster_id'], 'vm_uuid': f['vm_uuid'], 'vm_name': f.get('vm_name'),
            'cve': f['cve'], 'product': f['product'], 'installed': f.get('installed'), 'fixed_in': f.get('fixed_in'),
            'severity': f['severity'], 'cvss': f.get('cvss'), 'epss': f.get('epss'),
            'known_exploited': bool(f.get('kev')), 'exploited_msrc': bool(f.get('exploited')),
            'title': f.get('title'),
            'fix': _fix(f),
            'state': 'fixed' if f['state'] == 'fixed' else 'open',
            'reopened_at': _iso(f.get('reopened_at')),
            'decision': ({'kind': f['d_kind'], 'reason': f['d_reason'], 'due_date': _iso(f['d_due']),
                          'expires_at': _iso(f['d_expires'])} if f.get('d_kind') else None),
            'first_seen': _iso(f.get('first_seen')), 'last_seen': _iso(f.get('last_seen')), 'fixed_at': _iso(f.get('fixed_at')),
        })
    last = rows[-1]['change_seq'] if rows else after
    return out, last


def _iso(v):
    """The public API's form: UTC, second precision, Z. A date stays a date."""
    if isinstance(v, datetime):
        return v.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    return v.isoformat() if v is not None and hasattr(v, 'isoformat') else v
