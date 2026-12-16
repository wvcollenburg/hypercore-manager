"""Background scheduler: one daily cron job per enabled export schedule, plus one-off jobs
for 'Run now', imports and post-restart recovery. Single process by design."""
from __future__ import annotations

import logging
import os
import threading

from apscheduler.events import EVENT_JOB_MISSED
from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler

import db
import jobs
import vmedit

log = logging.getLogger('backup.scheduler')

# Work that takes minutes to hours (backups, exports, restores, imports, deployments) runs on its own, larger
# pool: on the shared 10-thread pool a busy night left one-off jobs waiting for a thread, and a job that waited
# longer than its grace time was dropped without a trace (a restore stayed RUNNING, a policy run blocked its
# plan for good). The minute ticks keep the default pool, so they never wait behind a long job.
LONG_WORKERS = 64
_scheduler = BackgroundScheduler(
    executors={'default': ThreadPoolExecutor(10), 'long': ThreadPoolExecutor(LONG_WORKERS)},
    job_defaults={
        'max_instances': 1,          # never run the same schedule twice at once
        'coalesce': True,            # collapse missed runs into one
        'misfire_grace_time': 3600,
    })


def _one_off(func, args: list, job_id: str) -> None:
    """A job asked for now (run now, restore, import, policy run, ...): on the long pool, and never dropped for
    starting late (misfire_grace_time None: however long it waited for a thread)."""
    _scheduler.add_job(func, args=args, id=job_id, replace_existing=True, executor='long', misfire_grace_time=None)


def _on_missed(event) -> None:
    """A job APScheduler skipped (it started too late). Nothing else would ever close its row or its slot."""
    jid = str(event.job_id or '')
    head, _, num = jid.rpartition('-')
    if not num.isdigit():
        return
    n = int(num)
    msg = 'did not start: the backup service was too busy; start it again'
    log.error('job %s was missed (started too late) and skipped', jid)
    try:
        if head == 'policy-run':
            with _policy_runs_lock:
                _policy_runs.pop(n, None)
        elif head in ('restore', 'iso'):
            db.update_restore(n, status='ERROR', finished_at=db.now_utc(), message=f'Restore {msg}.')
        elif head in ('import', 'resume-import'):
            db.update_import(n, status='ERROR', finished_at=db.now_utc(), message=f'Import {msg}.')
        elif head == 'deploy':
            db.update_deployment(n, status='ERROR', finished_at=db.now_utc(), message=f'Deployment {msg}.')
        elif head == 'resume-run':
            db.update_run(n, status='ERROR', finished_at=db.now_utc(), message=f'Resume after a restart {msg}.')
    except Exception:                                   # noqa: BLE001 — a listener must never raise into APScheduler
        log.exception('could not record the missed job %s', jid)


_scheduler.add_listener(_on_missed, EVENT_JOB_MISSED)


def _job_id(schedule_id: int) -> str:
    return f'export-{schedule_id}'


def sync_jobs() -> int:
    """Reconcile APScheduler jobs with backup.plans (enabled schedules on enabled
    clusters). Called on start, after every change through the API, and periodically."""
    wanted = {}
    for s in db.get_schedules():
        # members of a backup schedule (policy) are started by the policy dispatcher instead
        if s['enabled'] and s.get('cluster_enabled', True) and not s.get('policy_id'):
            wanted[_job_id(s['id'])] = s
    for job in _scheduler.get_jobs():
        if job.id.startswith('export-') and job.id not in wanted:
            _scheduler.remove_job(job.id)
            log.info('Removed job %s', job.id)
    for job_id, s in wanted.items():
        hour, minute = s['run_time'].split(':')
        _scheduler.add_job(jobs.run_plan, trigger='cron', hour=int(hour), minute=int(minute), timezone=plan_timezone(s),
                           id=job_id, args=[s['id']], replace_existing=True, executor='long')
    return len(wanted)


def plan_timezone(plan: dict) -> str:
    """A plan's run time is local to its cluster: the zone HyperCore reports (or an admin typed),
    else the stack's TZ, else UTC. An unknown name falls back the same way rather than failing."""
    from zoneinfo import ZoneInfo
    for cand in (plan.get('cluster_timezone'), os.environ.get('TZ'), 'UTC'):
        if cand:
            try:
                ZoneInfo(cand)
                return cand
            except Exception:  # noqa: BLE001
                continue
    return 'UTC'


# plan id -> (cluster id, kind) of every policy run from dispatch until it finished. APScheduler drops a job
# from its store when it hands it to the thread pool, so the store alone would lose queued runs.
_policy_runs: dict = {}
_policy_runs_lock = threading.Lock()


def _policy_run(plan_id: int, policy_id: int, occurrence, full: str | None = None, manual: bool = False) -> None:
    import policies
    try:
        policies.run_member(plan_id, policy_id, occurrence, full, manual)
    finally:
        with _policy_runs_lock:
            _policy_runs.pop(plan_id, None)


def policy_tick() -> None:
    """Every minute: start the members of open backup schedules (see policies.tick)."""
    import policies

    def dispatch(plan_id, policy_id, occurrence, cluster_id, kind, full=None, manual=False):
        with _policy_runs_lock:
            _policy_runs[plan_id] = (cluster_id, kind)
        try:
            _one_off(_policy_run, [plan_id, policy_id, occurrence, full, manual], f'policy-run-{plan_id}')
        except Exception:
            with _policy_runs_lock:
                _policy_runs.pop(plan_id, None)
            raise
    with _policy_runs_lock:
        pending = dict(_policy_runs)
    try:
        policies.tick(dispatch, pending)
    except Exception:                                   # noqa: BLE001
        log.exception('policy dispatch failed')


def run_now(schedule_id: int) -> None:
    _one_off(jobs.run_plan, [schedule_id], f'manual-{schedule_id}')


def run_restore(restore_id: int) -> None:
    import restore
    _one_off(restore.run_restore, [restore_id], f'restore-{restore_id}')


def run_iso_delivery(restore_id: int) -> None:
    import flr
    _one_off(flr.deliver_iso, [restore_id], f'iso-{restore_id}')


def run_deployment(dep_id: int) -> None:
    import deploy
    _one_off(deploy.run_deployment, [dep_id], f'deploy-{dep_id}')


def run_proxy_update(proxy_id: int) -> None:
    import proxy_image
    _one_off(proxy_image.update_proxy, [proxy_id], f'proxy-update-{proxy_id}')


def update_proxies() -> None:
    """The service restarts with every stack update: bring the remote proxies to the new version."""
    import proxy_image
    try:
        proxy_image.update_all()
    except Exception:                                   # noqa: BLE001
        log.exception('proxy update pass failed')


def run_import(import_id: int) -> None:
    _one_off(jobs.run_import, [import_id], f'import-{import_id}')


def reconcile_interrupted() -> None:
    """Re-attach to runs/imports left RUNNING by a restart; rows with no task tag never got
    far enough to recover and are marked ERROR."""
    for r in db.get_active_runs():
        if r.get('mode') == 'incremental':
            # the proxy job may still be running, but its result is lost to us: fail the run, the
            # sweep removes clones. A delta that reached the copy may exist on the target without being
            # recorded; continuing would submit the same point again and the proxy refuses it every night,
            # so that plan starts a new chain with a full (a lost full leaves a chain without points, which
            # the next run replaces anyway)
            copied = r.get('point_kind') == 'delta' and r.get('blocks_changed') is not None
            if copied:
                db.update_schedule(r['schedule_id'], force_full=True)
            db.update_run(r['id'], status='ERROR', finished_at=db.now_utc(),
                          message='Interrupted by a restart; the next run '
                                  + ('starts a new chain with a full.' if copied else 'continues the chain.'))
            continue
        if r['task_tag']:
            _one_off(jobs.resume_export, [r['id']], f"resume-run-{r['id']}")
            log.info('Resuming interrupted export run %s (task %s)', r['id'], r['task_tag'])
        else:
            db.update_run(r['id'], status='ERROR', finished_at=db.now_utc(),
                          message='Interrupted by a restart before the export task started.')
    for x in db.get_deployments():
        if x['status'] == 'RUNNING':
            db.update_deployment(x['id'], status='ERROR', finished_at=db.now_utc(), message='Interrupted by a restart; check the VM on the cluster and register the proxy by hand if it is up.')
    interrupted = []
    for x in db.get_active_restores():
        db.update_restore(x['id'], status='ERROR', finished_at=db.now_utc(), message='Interrupted by a restart.')
        interrupted.append(x['id'])
    if interrupted:
        # their staging disks on the proxy VM and the half-built VM go, off the start path (HyperCore calls)
        import restore
        _one_off(restore.cleanup_interrupted, [interrupted], 'restore-cleanup')
    for i in db.get_active_imports():
        if i['task_tag']:
            _one_off(jobs.resume_import, [i['id']], f"resume-import-{i['id']}")
            log.info('Resuming interrupted import %s (task %s)', i['id'], i['task_tag'])
        else:
            db.update_import(i['id'], status='ERROR', finished_at=db.now_utc(),
                             message='Interrupted by a restart before the import task started.')


def sweep_all() -> None:
    """Daily: stale anchor snapshots and clones left behind on every enabled cluster."""
    import cluster_registry
    import incremental
    for c in cluster_registry.list_enabled():
        try:
            out = incremental.sweep_cluster(c.cluster_id)
            if out['snapshots'] or out['clones']:
                log.info('sweep %s: %s', c.name, out)
        except Exception:        # noqa: BLE001
            log.exception('sweep failed for %s', c.name)
    try:
        import restore
        n = restore.sweep_staging()
        if n:
            log.info('restore staging disks left on proxy VMs: %s removed', n)
    except Exception:            # noqa: BLE001
        log.exception('restore staging sweep failed')
    try:
        db.prune_nights(90)
    except Exception:            # noqa: BLE001
        log.exception('pruning old schedule night plans failed')
    try:
        n = db.prune_verify_history(90)
        if n:
            log.info('verification history: %s rows older than 90 days removed', n)
    except Exception:            # noqa: BLE001
        log.exception('verification history pruning failed')
    try:
        n = db.prune_deployments(30)
        if n:
            log.info('deployment log: %s finished rows older than 30 days removed', n)
    except Exception:            # noqa: BLE001
        log.exception('deployment log pruning failed')


def verify_tick() -> None:
    """Every minute: hand idle proxies their next restore point to verify (verifier.py)."""
    import verifier
    try:
        verifier.tick()
    except Exception:                                   # noqa: BLE001 — database not migrated yet, or down
        log.debug('verify tick failed', exc_info=True)


def verify_overdue() -> None:
    """Every 10 minutes: alerts for chains not verified for twice their folder's interval."""
    import verifier
    try:
        out = verifier.check_overdue()
        if out['raised'] or out['resolved']:
            log.info('verification alerts: %s', out)
    except Exception:                                   # noqa: BLE001
        log.debug('overdue check failed', exc_info=True)
    import testrestore
    try:
        out = testrestore.check_overdue()
        if out['raised']:
            log.info('test restore alerts: %s', out)
    except Exception:                                   # noqa: BLE001
        log.debug('test overdue check failed', exc_info=True)


def test_tick() -> None:
    """Every minute: queue due test-restore rounds and start what may start (testrestore.py)."""
    import testrestore
    try:
        testrestore.tick()
    except Exception:                                   # noqa: BLE001 — database not migrated yet, or down
        log.debug('test restore tick failed', exc_info=True)


def vuln_tick() -> None:
    """Every 10 minutes: clean up what scans left, then scan snapshots for VMs whose inventory is too old
    (vulnscan.py; off unless a folder switched scanning on)."""
    import vulnscan
    try:
        n = vulnscan.tick()
        if n:
            log.info('vulnerability scan: %s VM(s) read from a scan snapshot', n)
    except Exception:                                   # noqa: BLE001 — database not migrated yet, or down
        log.debug('vulnerability scan tick failed', exc_info=True)


def vuln_match() -> None:
    """Every 5 minutes: match new inventories (and, once a day, all of them against fresh data) in the scanner
    service, expire mutes (vulnmatch.py). Nothing to do while no VM was ever scanned."""
    import vulnmatch
    try:
        r = vulnmatch.tick()
        if r.get('matched'):
            log.info('vulnerability matching: %s VM(s) matched, %s waiting', r['matched'], r.get('waiting', 0))
    except Exception:                                   # noqa: BLE001 — database not migrated yet, or down
        log.debug('vulnerability matching tick failed', exc_info=True)


def test_sweep() -> None:
    """Test VMs whose test is done (kept failures once their time is up), and leftovers of a restart."""
    import testrestore
    try:
        n = testrestore.sweep()
        if n:
            log.info('test restore sweep: %s test VM(s) deleted', n)
    except Exception:                                   # noqa: BLE001
        log.exception('test restore sweep failed')


def _test_reconcile() -> None:
    try:
        n = db.interrupted_test_runs()
        if n:
            log.warning('%d test restore(s) were interrupted by a restart; their VMs are removed by the sweep', n)
    except Exception:                                   # noqa: BLE001
        log.debug('test reconcile skipped (database not ready)', exc_info=True)
    test_sweep()


def _verify_reconcile() -> None:
    try:
        n = db.interrupted_verify_runs()
        if n:
            log.info('%d verification(s) were interrupted by a restart; those points are verified again later', n)
    except Exception:                                   # noqa: BLE001
        log.debug('verify reconcile skipped (database not ready)', exc_info=True)


def enqueue_vm_change(change_id: int) -> None:
    _one_off(vmedit.run, [change_id], f'vmedit-{change_id}')


def _vm_changes_reconcile() -> None:
    try:
        n = vmedit.interrupted()
        if n:
            log.warning('%d VM change(s) were interrupted by a restart; marked failed', n)
    except Exception:                                   # noqa: BLE001
        log.warning('VM change reconcile skipped (database not ready)', exc_info=True)


def vm_change_tick() -> None:
    try:
        vmedit.tick(enqueue_vm_change)
    except Exception:                                   # noqa: BLE001 — database not migrated yet, or down
        log.debug('vm change tick failed', exc_info=True)


def start(sync_interval_seconds: int = 60) -> None:
    _scheduler.start()
    # VM edits and power actions: due sets start within 15 s of their time; a set left running by a
    # restart is marked failed (its outcome is unknown) instead of being run twice
    # (a few seconds after start, off the start path: the database may still be migrating or slow to answer)
    from datetime import datetime as _dt, timedelta as _td
    _scheduler.add_job(_vm_changes_reconcile, trigger='date', run_date=_dt.now() + _td(seconds=5), id='vmedit-reconcile',
                       replace_existing=True)
    _scheduler.add_job(vm_change_tick, trigger='interval', seconds=15, id='vmedit-tick', replace_existing=True,
                       next_run_time=_dt.now() + _td(seconds=20))
    _scheduler.add_job(sync_jobs, trigger='interval', seconds=sync_interval_seconds, id='sync', replace_existing=True)
    _scheduler.add_job(policy_tick, trigger='cron', second=5, id='policy-tick', replace_existing=True)
    _scheduler.add_job(sweep_all, trigger='cron', hour=4, minute=30, id='sweep', replace_existing=True, executor='long')
    # planned verification (per folder, point by point); replaces the Sunday 05:00 re-read of every chain
    _scheduler.add_job(_verify_reconcile, trigger='date', run_date=_dt.now() + _td(seconds=10), id='verify-reconcile',
                       replace_existing=True)
    _scheduler.add_job(verify_tick, trigger='interval', seconds=60, id='verify-tick', replace_existing=True,
                       next_run_time=_dt.now() + _td(seconds=90))
    _scheduler.add_job(verify_overdue, trigger='interval', minutes=10, id='verify-overdue', replace_existing=True,
                       next_run_time=_dt.now() + _td(seconds=150))
    # test restores: one tick a minute, a sweep of finished test VMs every 15 minutes (and once after a restart)
    _scheduler.add_job(_test_reconcile, trigger='date', run_date=_dt.now() + _td(seconds=200), id='test-reconcile',
                       replace_existing=True)
    _scheduler.add_job(test_tick, trigger='interval', seconds=60, id='test-tick', replace_existing=True,
                       next_run_time=_dt.now() + _td(seconds=240))
    _scheduler.add_job(test_sweep, trigger='interval', minutes=15, id='test-sweep', replace_existing=True,
                       next_run_time=_dt.now() + _td(seconds=900))
    # vulnerability scan: snapshots for stale inventories, inside each folder's hours; long-running, so its own executor
    _scheduler.add_job(vuln_tick, trigger='interval', minutes=10, id='vuln-tick', replace_existing=True, executor='long',
                       next_run_time=_dt.now() + _td(seconds=300))
    # matching waits on the scanner service (Grype: seconds to a minute per VM): kept off the backup executor
    _scheduler.add_job(vuln_match, trigger='interval', minutes=5, id='vuln-match', replace_existing=True,
                       next_run_time=_dt.now() + _td(seconds=180))
    # first sweep a little after start: the dashboard applies new migrations at the same moment
    from datetime import datetime, timedelta
    _scheduler.add_job(sweep_all, trigger='date', run_date=datetime.now() + timedelta(seconds=120), id='sweep-start', replace_existing=True, executor='long')
    # proxies follow the stack's version: one pass shortly after every (re)start, when the dashboard is up again
    _scheduler.add_job(update_proxies, trigger='date', run_date=datetime.now() + timedelta(seconds=180), id='proxy-update-start', replace_existing=True, executor='long')
    # on an upgrade the dashboard may still be applying the migrations this code reads: log and let
    # the periodic sync (and a delayed reconcile) catch up instead of taking the service down
    try:
        n = sync_jobs()
        _after_start()
        log.info('Scheduler started with %d active schedule(s)', n)
    except Exception:                                   # noqa: BLE001
        log.exception('Scheduler start: database not ready, retrying with the periodic sync')
        _scheduler.add_job(_after_start, trigger='date', run_date=datetime.now() + timedelta(seconds=90),
                           id='reconcile-start', replace_existing=True)


def _after_start() -> None:
    reconcile_interrupted()
    catch_up()


# Standalone plans live in APScheduler's memory job store: a run time that passed while the service was down
# (a stack update at night) was simply skipped until the next day. One missed within this window runs at start.
CATCH_UP_HOURS = 4


def missed_fire(run_time: str, tz: str, now):
    """The plan's last daily run time before `now` (aware), when it lies within CATCH_UP_HOURS; else None."""
    from datetime import timedelta as _td
    from zoneinfo import ZoneInfo
    local = now.astimezone(ZoneInfo(tz))
    hh, mm = (int(x) for x in run_time.split(':'))
    fire = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if fire > local:
        fire -= _td(days=1)
    return fire if local - fire <= _td(hours=CATCH_UP_HOURS) else None


def catch_up(now=None) -> list[int]:
    """Start every standalone plan whose run time passed in the last CATCH_UP_HOURS without a run since."""
    from datetime import datetime as _dt, timezone as _tz
    now = now or _dt.now(_tz.utc)
    started = []
    for s in db.get_schedules():
        if not s['enabled'] or not s.get('cluster_enabled', True) or s.get('policy_id'):
            continue                                     # policy members: the dispatcher works from its windows
        try:
            fire = missed_fire(s['run_time'], plan_timezone(s), now)
        except (ValueError, AttributeError):
            continue
        if fire is None:
            continue
        last = db.last_run_for(s['id'])
        if last and last.get('started_at') and last['started_at'] >= fire:
            continue
        log.warning('plan %s (%s) missed its run at %s while the service was down: running it now', s['id'], s['vm_name'],
                    fire.isoformat(timespec='minutes'))
        run_now(s['id'])
        started.append(s['id'])
    return started


def next_run_time(schedule_id: int):
    job = _scheduler.get_job(_job_id(schedule_id))
    return job.next_run_time if job else None


def shutdown() -> None:
    _scheduler.shutdown(wait=False)
