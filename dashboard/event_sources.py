"""
event_sources.py — the public API's events that follow a state (plans/SPEC-public-api-v1.md 3.13), derived every
minute from what HCM already knows: the collector's data, the alert list, backup runs and alerts, findings and
Foresight's forecasts. One place instead of a hook in every service: a source only has to say what is wrong now;
hcm_events.Events.reconcile opens what is new (or got worse) and resolves what is gone.

Each pass returns {type: (opened, resolved)}. A pass that cannot see its source (InfluxDB or the backup service not
answering) leaves its open events alone: not knowing is not solved.

    cluster_pass(ev, h, pub)   cluster.unreachable, cluster.node_offline, cluster.condition, replication.stalled
    backup_pass(ev, h)         backup.failed, backup.late, backup.verify_failed, backup.test_restore_failed
    vuln_pass(ev, h)           vuln.kev_found, vuln.critical_open, vuln.high_open, vuln.out_of_support,
                               vuln.mitigation_failed
    capacity_pass(ev, h)       capacity.exhaustion
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import public_data

NEW_CLUSTER_GRACE = timedelta(minutes=10)     # a cluster just added is not unreachable before its first poll
CAPACITY_HORIZON_DAYS = 180                  # a forecast further out than this is no event
TOP_FINDINGS = 10
_FORESIGHT = {'WARNING': 'warning', 'CRITICAL': 'critical', 'EMERGENCY': 'critical'}


def _rows(h, sql: str, params=()) -> list[dict]:
    with h.pg() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]


def _iso(v):
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    return str(v)


# ── clusters ──────────────────────────────────────────────────────────────────────────────────────────
def cluster_pass(ev, h, pub, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    cl = h.enabled_clusters()
    cids = [c.cluster_id for c in cl]
    _, fresh = pub.node_data(cids)           # raises when InfluxDB does not answer: the whole pass waits
    registered = {r['cluster_id']: r['registered_at'] for r in _rows(
        h, 'SELECT cluster_id::text AS cluster_id, registered_at FROM config.clusters WHERE cluster_id = ANY(%s::uuid[])',
        (cids,))} if cids else {}
    out = {}

    # unreachable: no data of the last 5 minutes (the same rule as /status and /clusters)
    reachable, down = [], {}
    for c in cl:
        t = fresh.get(c.cluster_id)
        if t is not None and (now - t).total_seconds() < public_data.STALE_SECONDS:
            reachable.append(c)
            continue
        reg = registered.get(c.cluster_id)
        if t is None and reg is not None and now - reg < NEW_CLUSTER_GRACE:
            continue
        down[f'cluster:{c.cluster_id}:reach'] = {
            'severity': 'critical', 'title': f'Cluster {c.name} does not answer',
            'detail': f'No data from the cluster since {_iso(t)}.' if t else 'No data from the cluster yet.',
            'cluster_id': c.cluster_id, 'link': '/', 'data': {'last_poll': _iso(t)}}
    out['cluster.unreachable'] = ev.reconcile('cluster.unreachable', 'cluster:', down,
                                              resolve_title=lambda r: (r.get('title') or '').replace(' does not answer',
                                                                                                    ' answers again'))
    rids = [c.cluster_id for c in reachable]
    names = {c.cluster_id: c.name for c in cl}

    # nodes: only in clusters that answer (an unreachable cluster's node states are old)
    offline: dict[str, dict] = {cid: {} for cid in rids}
    if rids:
        for n in _rows(h, '''SELECT cluster_id::text AS cluster_id, node_uuid, peer_id, lan_ip, network_status
                                FROM config.cluster_nodes
                               WHERE cluster_id = ANY(%s::uuid[]) AND present AND upper(network_status) = 'OFFLINE' ''',
                       (rids,)):
            label = n['lan_ip'] or f"peer {n['peer_id']}"
            offline[n['cluster_id']][f"node:{n['cluster_id']}:{n['node_uuid']}"] = {
                'severity': 'critical', 'title': f"Node {label} of {names.get(n['cluster_id'])} is offline",
                'cluster_id': n['cluster_id'], 'node_uuid': n['node_uuid'], 'link': '/',
                'data': {'lan_ip': n['lan_ip'], 'peer_id': n['peer_id']}}
    total = [0, 0]
    for cid in rids:
        o, r = ev.reconcile('cluster.node_offline', f'node:{cid}:', offline[cid],
                            resolve_title=lambda r: (r.get('title') or '').replace(' is offline', ' is online again'))
        total[0] += o
        total[1] += r
    out['cluster.node_offline'] = tuple(total)

    # HyperCore conditions: the alert list's own ids, so an event and its alert share one key
    total = [0, 0]
    alerts = h.alert_items(rids) if rids else {}
    for cid in rids:
        a = alerts.get(cid) or {}
        if not a.get('conditions_ok', True):
            continue
        now_open, muted = {}, set()
        for it in a.get('items') or []:
            if it.get('kind') != 'condition':
                continue
            key = f"{cid}:{it['key']}"
            if it.get('muted_until'):
                muted.add(key)
                continue
            now_open[key] = {'severity': it['severity'], 'title': it.get('description') or it.get('name'),
                             'cluster_id': cid, 'node_uuid': it.get('node_uuid') or None, 'link': '/',
                             'data': {'code': it.get('name'), 'object': it.get('node_uuid') or None,
                                      'node_uuid': it.get('node_uuid') or None,
                                      'hypercore_severity': it.get('raw_severity')}}
        o, r = ev.reconcile('cluster.condition', f'{cid}:condition:', now_open,
                            resolve_data=lambda k, m=muted: {'resolution': 'muted' if k in m else 'cleared'})
        total[0] += o
        total[1] += r
    out['cluster.condition'] = tuple(total)

    # replication: enabled and 60 minutes without movement (the collector keeps the movement)
    total = [0, 0]
    by_cluster: dict[str, dict] = {cid: {} for cid in rids}
    for r in pub.replication_rows(reachable) if reachable else []:
        if not r['stalled']:
            continue
        who = r['vm_uuid'] or r['replication_uuid']
        by_cluster[r['cluster_id']][f"repl:{r['cluster_id']}:{who}"] = {
            'severity': 'warning', 'title': f"Replication of {r['vm_name'] or who} does not move",
            'detail': f"Nothing replicated since {r['last_movement'] or 'unknown'}.",
            'cluster_id': r['cluster_id'], 'vm_uuid': r['vm_uuid'], 'link': '/',
            'data': {'replication_uuid': r['replication_uuid'], 'last_replicated': r['last_replicated'],
                     'last_movement': r['last_movement']}}   # no target cluster: it may lie outside a reader's place
    for cid in rids:
        o, r = ev.reconcile('replication.stalled', f'repl:{cid}:', by_cluster[cid],
                            resolve_title=lambda r: (r.get('title') or '').replace(' does not move', ' moves again'))
        total[0] += o
        total[1] += r
    out['replication.stalled'] = tuple(total)
    return out


# ── backups ───────────────────────────────────────────────────────────────────────────────────────────
def _clean(msg):
    from public_api import _clean_message
    return _clean_message(msg)


def backup_pass(ev, h, now: datetime | None = None) -> dict:
    cids = [c.cluster_id for c in h.enabled_clusters()]
    out = {}
    if not cids:
        for t, p in (('backup.failed', 'backup:'), ('backup.late', 'backup-late:'), ('backup.verify_failed', 'verify:'),
                     ('backup.test_restore_failed', 'testrestore:')):
            out[t] = ev.reconcile(t, p, {})
        return out

    # failed: the VM's newest finished run is an error (a SKIPPED run says nothing either way)
    failed = {}
    for r in _rows(h, '''SELECT DISTINCT ON (s.cluster_id, s.vm_uuid) s.cluster_id::text AS cluster_id, s.vm_uuid,
                                s.vm_name, r.id, r.status, r.message, r.finished_at, r.policy_id
                           FROM backup.runs r JOIN backup.plans s ON s.id = r.schedule_id
                          WHERE s.cluster_id = ANY(%s::uuid[]) AND r.status IN ('COMPLETE', 'ERROR')
                            AND r.finished_at > NOW() - INTERVAL '90 days' AND s.retired_at IS NULL
                          ORDER BY s.cluster_id, s.vm_uuid, r.finished_at DESC, r.id DESC''', (cids,)):
        if r['status'] != 'ERROR':
            continue
        name = r['vm_name'] or r['vm_uuid']
        msg = _clean(r['message'])
        failed[f"backup:{r['cluster_id']}:{r['vm_uuid']}"] = {
            'severity': 'critical', 'title': f'Backup of {name} failed', 'detail': msg or None,
            'cluster_id': r['cluster_id'], 'vm_uuid': r['vm_uuid'], 'link': '/', 'at': r['finished_at'],
            'data': {'run_id': r['id'], 'policy_id': r['policy_id'], 'message': msg}}
    out['backup.failed'] = ev.reconcile('backup.failed', 'backup:', failed,
                                        resolve_title=lambda r: (r.get('title') or '').replace(' failed', ' succeeded again'))

    # late: the backup service's own rule (2 hours past the preferred finish after the last success)
    vms = _rows(h, '''SELECT DISTINCT ON (cluster_id, vm_uuid) cluster_id::text AS cluster_id, vm_uuid, vm_name
                        FROM backup.plans WHERE cluster_id = ANY(%s::uuid[]) AND enabled AND retired_at IS NULL
                       ORDER BY cluster_id, vm_uuid, id DESC''', (cids,))
    if vms:
        status, body = h.backup_call('POST', 'protection', {'vms': vms})
    else:
        status, body = 200, {'vms': []}
    if status == 200 and isinstance(body, dict):
        late = {}
        for p in body.get('vms') or []:
            if not p.get('late'):
                continue
            name = p.get('vm_name') or p['vm_uuid']
            late[f"backup-late:{p['cluster_id']}:{p['vm_uuid']}"] = {
                'severity': 'warning', 'title': f'Backup of {name} is late', 'cluster_id': p['cluster_id'],
                'vm_uuid': p['vm_uuid'], 'link': '/',
                'data': {'last_success': p.get('last_success'), 'expected_by': p.get('expected_by'),
                         'policy_id': (p.get('policy') or {}).get('policy_id')}}
        out['backup.late'] = ev.reconcile('backup.late', 'backup-late:', late,
                                          resolve_title=lambda r: (r.get('title') or '').replace(' is late', ' is on time again'))

    # verification and test restores: the backup service's own open alerts
    verify, test = {}, {}
    for a in _rows(h, '''SELECT id, kind, cluster_id::text AS cluster_id, chain_id, vm_uuid, vm_name, detail, created_at
                           FROM backup.verify_alerts
                          WHERE resolved_at IS NULL AND cluster_id = ANY(%s::uuid[]) AND kind IN ('failed', 'test_failed')''',
                   (cids,)):
        name = a['vm_name'] or a['vm_uuid'] or f"chain {a['chain_id']}"
        if a['kind'] == 'failed':
            verify[f"verify:{a['cluster_id']}:{a['chain_id']}"] = {
                'severity': 'critical', 'title': f'Verification of the backups of {name} failed',
                'detail': _clean(a['detail']), 'cluster_id': a['cluster_id'], 'vm_uuid': a['vm_uuid'], 'link': '/',
                'at': a['created_at'], 'data': {'chain_id': a['chain_id']}}
        else:
            test[f"testrestore:{a['cluster_id']}:{a['vm_uuid']}"] = {
                'severity': 'critical', 'title': f'Test restore of {name} failed', 'detail': _clean(a['detail']),
                'cluster_id': a['cluster_id'], 'vm_uuid': a['vm_uuid'], 'link': '/', 'at': a['created_at'],
                'data': {}}
    out['backup.verify_failed'] = ev.reconcile('backup.verify_failed', 'verify:', verify)
    out['backup.test_restore_failed'] = ev.reconcile('backup.test_restore_failed', 'testrestore:', test)
    return out


# ── vulnerabilities ───────────────────────────────────────────────────────────────────────────────────
def _muted_sql() -> str:
    # the same rule as the backup service's (backup/db.py _MUTED): this VM, a tag, its cluster or its folder
    return '''EXISTS (SELECT 1 FROM vuln.decisions d
                     WHERE d.kind = 'mute' AND d.ended_at IS NULL AND d.expires_at > NOW()
                       AND d.cve = f.cve AND d.product = f.product
                       AND ((d.scope = 'vm' AND d.cluster_id = f.cluster_id AND d.vm_uuid = f.vm_uuid)
                         OR (d.scope = 'tag' AND d.cluster_id = f.cluster_id AND d.tag = ANY(COALESCE((SELECT t.tags FROM vuln.vm_status t
                                    WHERE t.cluster_id = f.cluster_id AND t.vm_uuid = f.vm_uuid), '{}')))
                         OR (d.scope = 'cluster' AND d.cluster_id = f.cluster_id)
                         OR (d.scope = 'folder' AND d.folder_id = (SELECT c.folder_id FROM config.clusters c
                                                                   WHERE c.cluster_id = f.cluster_id))))'''


def _fix(f: dict) -> dict | None:
    if f.get('kb'):
        return {'kb': f['kb'], 'text': f"Install {f['kb']}"}
    if f.get('fixed_in'):
        return {'kb': None, 'text': f"Update {f['product']} to {f['fixed_in']}"}
    return None


def vuln_pass(ev, h) -> dict:
    cids = [c.cluster_id for c in h.enabled_clusters()]
    out = {}
    rows = _rows(h, f'''SELECT f.cluster_id::text AS cluster_id, f.vm_uuid, st.vm_name, f.cve, f.product, f.severity,
                               f.cvss, f.epss, f.kev, f.kb, f.fixed_in, {_muted_sql()} AS muted
                          FROM vuln.findings f
                          LEFT JOIN vuln.vm_status st ON st.cluster_id = f.cluster_id AND st.vm_uuid = f.vm_uuid
                         WHERE f.cluster_id = ANY(%s::uuid[]) AND f.state <> 'fixed'
                           AND (f.kev OR f.severity IN ('critical', 'high'))''', (cids,)) if cids else []

    # one event per known-exploited finding; muted resolves it (resolution muted), the mute's end reopens it
    kev, kev_muted = {}, set()
    per_vm: dict[tuple, dict] = {}
    for f in rows:
        name = f['vm_name'] or f['vm_uuid']
        key = f"vuln:{f['cluster_id']}:{f['vm_uuid']}:{f['cve']}:{f['product']}"
        if f['kev']:
            if f['muted']:
                kev_muted.add(key)
            else:
                kev[key] = {'severity': 'critical', 'title': f"{f['cve']} (known exploited) in {f['product']} on {name}",
                            'cluster_id': f['cluster_id'], 'vm_uuid': f['vm_uuid'], 'link': '/',
                            'data': {'cve': f['cve'], 'product': f['product'], 'cvss': f['cvss'], 'epss': f['epss'],
                                     'fix': _fix(f)}}
        if not f['muted'] and f['severity'] in ('critical', 'high'):
            v = per_vm.setdefault((f['cluster_id'], f['vm_uuid']), {'name': name, 'critical': [], 'high': []})
            v[f['severity']].append(f)
    out['vuln.kev_found'] = ev.reconcile('vuln.kev_found', 'vuln:', kev,
                                         resolve_data=lambda k: {'resolution': 'muted' if k in kev_muted else 'fixed'})

    # per VM: one event while it has unmuted critical (or high) findings, not one per finding
    for sev, typ, prefix, level in (('critical', 'vuln.critical_open', 'vuln-crit:', 'warning'),
                                    ('high', 'vuln.high_open', 'vuln-high:', 'notice')):
        now_open = {}
        for (cid, vm), v in per_vm.items():
            found = v[sev]
            if not found:
                continue
            found.sort(key=lambda f: (not f['kev'], -(f['cvss'] or 0), f['cve']))
            now_open[f'{prefix}{cid}:{vm}'] = {
                'severity': level, 'title': f"{len(found)} open {sev} vulnerabilities on {v['name']}",
                'cluster_id': cid, 'vm_uuid': vm, 'link': '/',
                'data': {sev: len(found), 'top': [{'cve': f['cve'], 'product': f['product']} for f in found[:TOP_FINDINGS]]}}
        out[typ] = ev.reconcile(typ, prefix, now_open,
                                resolve_title=lambda r, s=sev: f"No open {s} vulnerabilities left: "
                                                               + (r.get('title') or '').split(' on ', 1)[-1])

    # operating systems past their end of support
    eos = {}
    for s in _rows(h, '''SELECT cluster_id::text AS cluster_id, vm_uuid, vm_name, systems FROM vuln.vm_status
                          WHERE cluster_id = ANY(%s::uuid[]) AND eol_status = 'eol' ''', (cids,)) if cids else []:
        systems = s['systems'] if not isinstance(s['systems'], str) else json.loads(s['systems'])
        for sys_ in systems or []:
            eol = sys_.get('eol') or {}
            if eol.get('status') != 'eol':
                continue
            os_name = (sys_.get('os') or {}).get('PRETTY_NAME') or (sys_.get('os') or {}).get('NAME') or sys_.get('kind') or 'os'
            eos[f"eos:{s['cluster_id']}:{s['vm_uuid']}:{os_name}"] = {
                'severity': 'warning', 'title': f"{os_name} on {s['vm_name'] or s['vm_uuid']} is out of support",
                'cluster_id': s['cluster_id'], 'vm_uuid': s['vm_uuid'], 'link': '/',
                'data': {'os': os_name, 'end_of_support': eol.get('eol') or eol.get('support')}}
    out['vuln.out_of_support'] = ev.reconcile('vuln.out_of_support', 'eos:', eos)

    # a "mitigated" mute whose checks stopped holding (HCM lifted it): open until the finding is fixed or muted again
    mit = {}
    for d in _rows(h, '''SELECT d.id, d.cluster_id::text AS cluster_id, d.vm_uuid, d.scope, d.cve, d.product, d.ended_at
                           FROM vuln.decisions d
                          WHERE d.end_reason = 'mitigation' AND d.ended_at > NOW() - INTERVAL '90 days'
                            AND d.cluster_id = ANY(%s::uuid[])
                            AND NOT EXISTS (SELECT 1 FROM vuln.decisions n WHERE n.ended_at IS NULL AND n.cluster_id = d.cluster_id
                                              AND n.cve = d.cve AND n.product = d.product AND n.created_at > d.ended_at)
                            AND EXISTS (SELECT 1 FROM vuln.findings f WHERE f.cluster_id = d.cluster_id AND f.cve = d.cve
                                          AND f.product = d.product AND f.state <> 'fixed'
                                          AND (d.vm_uuid IS NULL OR f.vm_uuid = d.vm_uuid))''', (cids,)) if cids else []:
        where = d['vm_uuid'] or d['scope']
        mit[f"mitig:{d['cluster_id']}:{where}:{d['cve']}"] = {
            'severity': 'critical', 'title': f"The mitigation of {d['cve']} in {d['product']} no longer holds",
            'cluster_id': d['cluster_id'], 'vm_uuid': d['vm_uuid'], 'link': '/', 'at': d['ended_at'],
            'data': {'cve': d['cve'], 'product': d['product']}}
    out['vuln.mitigation_failed'] = ev.reconcile('vuln.mitigation_failed', 'mitig:', mit)
    return out


# ── capacity ──────────────────────────────────────────────────────────────────────────────────────────
def capacity_pass(ev, h) -> dict:
    cids = [c.cluster_id for c in h.enabled_clusters()]
    names = {c.cluster_id: c.name for c in h.enabled_clusters()}
    now_open = {}
    for r in _rows(h, '''SELECT DISTINCT ON (cluster_id, node_uuid, resource_dimension)
                                cluster_id::text AS cluster_id, node_uuid::text AS node_uuid,
                                resource_dimension::text AS resource, days_until_exhaustion, exhaustion_date,
                                severity::text AS severity
                           FROM recommendations.resource_exhaustion
                          WHERE cluster_id = ANY(%s::uuid[]) AND expires_at > NOW()
                          ORDER BY cluster_id, node_uuid, resource_dimension, calculated_at DESC''', (cids,)) if cids else []:
        sev = _FORESIGHT.get(r['severity'])
        days = r['days_until_exhaustion']
        if sev is None or days is None or days > CAPACITY_HORIZON_DAYS:
            continue
        where = f"node {r['node_uuid']}" if r['node_uuid'] else names.get(r['cluster_id'])
        now_open[f"cap:{r['cluster_id']}:{r['node_uuid'] or '-'}:{r['resource']}"] = {
            'severity': sev, 'title': f"{r['resource']} of {where} runs out in {int(days)} days",
            'cluster_id': r['cluster_id'], 'node_uuid': r['node_uuid'], 'link': '/',
            'data': {'resource': r['resource'], 'days_until_exhaustion': days, 'exhaustion_date': _iso(r['exhaustion_date'])}}
    return {'capacity.exhaustion': ev.reconcile('capacity.exhaustion', 'cap:', now_open)}
