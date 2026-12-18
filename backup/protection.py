"""
protection.py — per VM: is it protected, when did it last succeed, and is it late (plans/SPEC-public-api-v1.md 3.8).

"Late" (decided 2026-12-18): HCM has no RPO setting. A VM is late when the run its plan should have made after
the last success should have finished (the schedule's preferred finish) more than GRACE ago, and no newer
success came. `expected_by` is the moment it turns late. A plan with its own daily time (no schedule) counts
as a daily schedule opening at that time, expected to finish LEGACY_FINISH later.

The rule is pure (expected_by, summarise); vm_rows() reads the plans, runs, points and test restores.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

import recurrence

GRACE = timedelta(hours=2)
LEGACY_FINISH = timedelta(hours=6)


def _schedule_of(plan: dict) -> Optional[dict]:
    """The schedule a plan runs on, in recurrence's policy shape; None when it does not run by itself."""
    if not plan.get('enabled'):
        return None
    if plan.get('policy_id'):
        if not plan.get('pol_enabled'):
            return None
        return {'rrule': plan['pol_rrule'], 'starts_on': plan.get('pol_starts_on'), 'timezone': plan.get('pol_timezone'),
                'window_open': plan['pol_window_open'], 'preferred_finish': plan['pol_preferred_finish']}
    run_time = plan.get('run_time') or ''
    try:
        opens = recurrence.parse_hhmm(run_time)
    except Exception:  # noqa: BLE001 — a plan without a valid time never runs by itself
        return None
    fin = (datetime.combine(datetime(2026, 1, 1).date(), opens) + LEGACY_FINISH).time()
    return {'rrule': 'FREQ=DAILY', 'starts_on': None, 'timezone': plan.get('cluster_timezone') or 'UTC',
            'window_open': run_time, 'preferred_finish': fin.strftime('%H:%M')}


def expected_by(plan: dict, last_success: Optional[datetime], now: datetime) -> Optional[datetime]:
    """When this plan turns late if no new success comes: the preferred finish of the first run after the
    last success (or after the plan was made) plus GRACE. None for a plan that does not run by itself."""
    sched = _schedule_of(plan)
    if sched is None:
        return None
    anchor = last_success or plan.get('created_at') or now
    try:
        nxt = recurrence.occurrences(sched, anchor, 1)
        if not nxt:
            return None
        return recurrence.window_for(sched, nxt[0]).finish + GRACE
    except Exception:  # noqa: BLE001 — a rule recurrence cannot read: no verdict rather than a wrong one
        return None


def summarise(plans: list[dict], extra: dict, now: datetime, proxy: bool) -> dict:
    """One VM's row from its plans (each with last_success/last_failure/last_status/last_run_id) and
    extra (restore_points, last_verified, test)."""
    active = [p for p in plans if _schedule_of(p) is not None]
    primary = (next((p for p in active if p.get('mode') == 'incremental'), None) or (active[0] if active else None)
               or (plans[0] if plans else None))
    successes = [p['last_success'] for p in plans if p.get('last_success')]
    failures = [p['last_failure'] for p in plans if p.get('last_failure')]
    last = max((p for p in plans if p.get('last_run_id')), key=lambda p: p['last_run_id'], default=None)
    deadlines = [d for d in (expected_by(p, p.get('last_success'), now) for p in active) if d is not None]
    exp = min(deadlines) if deadlines else None
    protected = bool(active) and not proxy
    return {
        'protected': protected,
        'reason': 'backup_proxy' if proxy else (None if active else ('no_plan' if not plans else 'plan_disabled')),
        'policy': ({'policy_id': primary.get('policy_id'), 'name': primary.get('pol_name'),
                    'kind': primary.get('mode') or primary.get('pol_kind')} if primary else None),
        'last_success': max(successes) if successes else None,
        'last_failure': max(failures) if failures else None,
        'last_status': last.get('last_status') if last else None,
        'expected_by': exp if protected else None,
        'late': bool(protected and exp is not None and now > exp),
        'restore_points': extra.get('restore_points', 0),
        'last_verified': extra.get('last_verified'),
        'last_test_restore': extra.get('test'),
    }


_PLANS_SQL = '''
SELECT s.id, s.cluster_id::text AS cluster_id, s.vm_uuid, s.vm_name, s.enabled, s.mode, s.policy_id, s.run_time,
       s.created_at, c.timezone AS cluster_timezone,
       pol.name AS pol_name, pol.kind AS pol_kind, pol.enabled AS pol_enabled, pol.rrule AS pol_rrule,
       pol.starts_on AS pol_starts_on, pol.timezone AS pol_timezone, pol.window_open AS pol_window_open,
       pol.preferred_finish AS pol_preferred_finish,
       (SELECT max(r.finished_at) FROM backup.runs r WHERE r.schedule_id = s.id AND r.status = 'COMPLETE') AS last_success,
       (SELECT max(r.finished_at) FROM backup.runs r WHERE r.schedule_id = s.id AND r.status = 'ERROR') AS last_failure,
       (SELECT r.id FROM backup.runs r WHERE r.schedule_id = s.id AND r.status <> 'RUNNING' ORDER BY r.id DESC LIMIT 1) AS last_run_id,
       (SELECT r.status FROM backup.runs r WHERE r.schedule_id = s.id AND r.status <> 'RUNNING' ORDER BY r.id DESC LIMIT 1) AS last_status
  FROM backup.plans s
  JOIN config.clusters c ON c.cluster_id = s.cluster_id
  LEFT JOIN backup.policies pol ON pol.id = s.policy_id
 WHERE s.cluster_id = ANY(%s::uuid[]) AND s.retired_at IS NULL
'''

_POINTS_SQL = '''
SELECT ch.cluster_id::text AS cluster_id, ch.vm_uuid, count(p.id) AS points, max(p.verified_at) AS last_verified
  FROM backup.chains ch JOIN backup.points p ON p.chain_id = ch.id AND p.status = 'ok'
 WHERE ch.cluster_id = ANY(%s::uuid[]) AND ch.status = 'active'
 GROUP BY 1, 2
'''

_TESTS_SQL = '''
SELECT DISTINCT ON (cluster_id, vm_uuid) cluster_id::text AS cluster_id, vm_uuid, status, finished_at
  FROM backup.test_runs
 WHERE cluster_id = ANY(%s::uuid[]) AND status IN ('passed', 'failed', 'error')
 ORDER BY cluster_id, vm_uuid, id DESC
'''


def vm_rows(db, cluster_ids: list[str], vms: dict[tuple[str, str], str], now: Optional[datetime] = None) -> list[dict]:
    """Per VM of the clusters: vms maps (cluster, vm uuid) to the VM's name for every VM that exists (from
    HyperCore); VMs with plans but gone from HyperCore are left out. db: the backup.db module."""
    now = now or datetime.now(timezone.utc)
    plans: dict[tuple, list] = {}
    for p in db._all(_PLANS_SQL, (cluster_ids,)):
        plans.setdefault((p['cluster_id'], p['vm_uuid']), []).append(p)
    extra: dict[tuple, dict] = {}
    for r in db._all(_POINTS_SQL, (cluster_ids,)):
        extra.setdefault((r['cluster_id'], r['vm_uuid']), {}).update(restore_points=int(r['points']),
                                                                    last_verified=r['last_verified'])
    try:
        for r in db._all(_TESTS_SQL, (cluster_ids,)):
            extra.setdefault((r['cluster_id'], r['vm_uuid']), {})['test'] = {
                'at': r['finished_at'], 'result': 'passed' if r['status'] == 'passed' else 'failed'}
    except Exception:  # noqa: BLE001 — before migration 053
        pass
    proxies = set()
    for cid in cluster_ids:
        proxies |= {(cid, p.get('vm_uuid')) for p in db.get_proxies(cid) if p.get('vm_uuid')}
    out = []
    for (cid, uuid), name in vms.items():
        row = summarise(plans.get((cid, uuid), []), extra.get((cid, uuid), {}), now, (cid, uuid) in proxies)
        out.append({'cluster_id': cid, 'vm_uuid': uuid, 'vm_name': name, **row})
    return out
