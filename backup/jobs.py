"""
jobs.py — the export and import jobs: trigger on HyperCore, poll the task, prune
retention, recover after a restart. Ported from hypercore-export-manager onto the
cluster registry and PostgreSQL. Jobs never raise into the scheduler thread.
"""
from __future__ import annotations

import logging
import re
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

import cluster_registry
import config as cfg_module
import db
from hypercore import HyperCoreClient, HyperCoreError

log = logging.getLogger('backup.jobs')
CFG = cfg_module.load()

TIMESTAMP_FMT = '%Y%m%d-%H%M%S'


def _now() -> datetime:
    return datetime.now(timezone.utc)


def safe_name(name: str) -> str:
    """VM names can contain characters that are awkward in folder names."""
    return re.sub(r'[^A-Za-z0-9._-]+', '_', name or '').strip('_') or 'vm'


def is_nfs(uri: str | None) -> bool:
    return (uri or '').strip().lower().startswith('nfs://')


def smb_only_error(what: str) -> str:
    """HyperCore imports and exports over SMB only (never nfs://): VM restores, test restores,
    export-mode plans and imports need an SMB target. Backups, verification and file-level
    restore run on the proxy and work on NFS too."""
    return (f'{what} needs an SMB target: HyperCore imports and exports over SMB only, and this target is NFS. '
            'Backups, verification and file recovery work on NFS; VM restores, test restores, export mode and Import do not.')


def build_path_uri(base: str, user: str | None, password: str | None) -> str:
    """Inject share credentials into a credential-free base URI.

    Users type a clean destination (smb://nas.local/share/path) plus username and
    password in separate fields; HyperCore's pathURI wants smb://user:pass@host/...
    with special characters percent-encoded. With no username the base is returned
    unchanged (NFS, anonymous shares, or a URI that already carries credentials)."""
    if not user:
        return base
    parts = urlsplit(base)
    # HyperCore accepts DOMAIN\\user (and plain user); normalise user@domain the same way the
    # SMB client does, so the form an admin typed never matters
    userinfo = quote(smb_username(user), safe='')
    if password:
        userinfo += ':' + quote(password, safe='')
    host = parts.hostname or parts.netloc
    netloc = f'{userinfo}@{host}'
    if parts.port:
        netloc += f':{parts.port}'
    return urlunsplit(parts._replace(netloc=netloc))


def tenant_slug(cluster) -> str:
    """Share subfolder for a cluster: the directory stored on its HyperCore Manager folder
    (config.folders.backup_dir, migration 055). Folders that existed before 055 keep their old
    name-derived directory; a newer folder gets `<name slug>-<first 8 of its id>` on first use,
    because folder names are unique per parent only and two tenants' "Production" folders must not
    share one directory. A rename never moves it. Clusters without a folder share one `no_folder`
    subfolder."""
    name = getattr(cluster, 'folder_name', None) if cluster is not None else None
    legacy = safe_name(name) if name else 'no_folder'
    folder_id = getattr(cluster, 'folder_id', None) if cluster is not None else None
    if not folder_id:
        return legacy
    try:
        stored = db.folder_backup_dir(str(folder_id), f'{legacy}-{str(folder_id)[:8]}')
    except Exception as e:                  # noqa: BLE001 -- database before migration 055: the old directory
        log.warning('backup directory of folder %s not readable, using its name: %s', folder_id, e)
        return legacy
    return stored or legacy


def location_for_cluster(cluster_id: str) -> dict | None:
    """Where a cluster's exports live: the share assigned to its folder, plus the tenant
    subfolder. Returns {base, user, password, prune_path, share_name, tenant} or None when the
    folder has no share (or the cluster has no folder)."""
    share = db.share_for_cluster(cluster_id)
    if not share:
        return None
    cluster = cluster_registry.get(cluster_id)
    tenant = tenant_slug(cluster)
    return {
        'base': f"{share['uri_base'].rstrip('/')}/{tenant}",
        'user': share.get('username') or '',
        'password': share.get('password') or '',
        'prune_path': f"{share['prune_path'].rstrip('/')}/{tenant}" if share.get('prune_path') else None,
        'share_name': share['name'],
        'tenant': tenant,
    }


def location_for_schedule(sched) -> dict:
    """The folder's share wins; a schedule that still carries its own destination (legacy,
    pre-shares) is honoured when the folder has none."""
    loc = location_for_cluster(sched['cluster_id'])
    if loc:
        return loc
    if not sched.get('path_uri_base'):
        raise HyperCoreError("no backup target is assigned to this cluster's folder (Settings → Targets, then Backup target in the folder's menu in the cluster switcher)")
    cluster = cluster_registry.get(sched['cluster_id'])
    tenant = tenant_slug(cluster)
    return {
        'base': f"{sched['path_uri_base'].rstrip('/')}/{tenant}",
        'user': sched.get('smb_user') or '',
        'password': db.decrypt_password(sched['smb_pass_enc']) if sched.get('smb_pass_enc') else '',
        'prune_path': f"{sched['prune_path'].rstrip('/')}/{tenant}" if sched.get('prune_path') else None,
        'share_name': None,
        'tenant': tenant,
    }


def under_location(uri: str | None, base: str | None) -> bool:
    """True when uri is base itself or lies inside it (no `..` segment): the only URIs a folder target's
    stored credentials may be put into."""
    if not uri or not base:
        return False
    uri, base = uri.rstrip('/').lower(), base.rstrip('/').lower()
    if '..' in urlsplit(uri).path.split('/'):
        return False
    return uri == base or uri.startswith(base + '/')


def effective_base(sched) -> str:
    """Kept for the API: the resolved <share>/<tenant> path, or '' when unresolvable."""
    try:
        return location_for_schedule(sched)['base']
    except HyperCoreError:
        return ''


def ensure_smb_dir(base_uri: str, user: str | None, password: str | None) -> None:
    """Create the tenant folder on an SMB share if it does not exist; HyperCore only creates
    the final (VM) folder of the pathURI, not its parents."""
    import smbclient
    unc, port = _smb_unc(base_uri)
    conn = {'username': smb_username(user), 'password': password, 'port': port}
    smbclient.makedirs(unc, exist_ok=True, **conn)


def client_for(cluster_id: str) -> HyperCoreClient:
    c = cluster_registry.get(cluster_id)
    if c is None:
        raise HyperCoreError('cluster is no longer registered')
    username, password = cluster_registry.credentials(cluster_id)
    return HyperCoreClient(host=c.host, username=username, password=password, verify_tls=bool(c.verify_tls),
                           cluster_id=c.cluster_id)


def derive_name(folder: str) -> str:
    """Strip a `[_uuid8]_YYYYMMDD-HHMMSS` export suffix to guess the original VM name."""
    m = re.match(r'^(.*?)(?:_[0-9a-f]{8})?_\d{8}-\d{6}$', folder or '')
    return m.group(1) if m else (folder or '')


# -------------------------------------------------------------- pre-flight
# Two cluster states fail every mutation for reasons unrelated to the request. A self-update makes
# the REST API read-only for its whole duration; a missing node (failure group) stops HyperCore from
# creating snapshots, and a snapshot is the first step of every export, backup, clone and restore.
_UPDATE_IDLE = frozenset({'', 'COMPLETE', 'ERROR', 'FAILED', 'CANCELLED', 'CANCELED', 'NONE', 'IDLE'})
# An update that a pre-check stopped stays in TERMINATING for good (seen on 9.8.7: "UPDATE TERMINATED:
# SecureBoot needs to be disabled on this node", 4%, still on the old build). Nothing is applied and
# nothing will finish it, so it must not defer backups; it is shown as a warning with the cluster's reason.
_UPDATE_TERMINATED = frozenset({'TERMINATING', 'TERMINATED'})


def _update_terminated(us: dict, stage: str) -> dict | None:
    notes = str((us.get('status') or {}).get('usernotes') or '').strip()
    if stage not in _UPDATE_TERMINATED and not notes.upper().startswith('UPDATE TERMINATED'):
        return None
    pct = us.get('percent'); ver = us.get('toVersion')
    reason = re.sub(r'^UPDATE TERMINATED:\s*', '', notes, flags=re.I).rstrip('. ')
    node = (us.get('status') or {}).get('node')
    detail = (f'cluster update' + (f' to {ver}' if ver else '') + ' was terminated'
              + (f' at {pct}%' if pct not in (None, '') else '') + (f' on node {node}' if node else '')
              + (f': {reason}' if reason else ''))
    # the key names this terminated update, so a mute of it does not hide the next one
    key = f"update_terminated:{us.get('toBuild') or ver or ''}:{node or ''}"
    return {'kind': 'update_terminated', 'key': key, 'detail': detail}


def preflight_of(update_status: dict, nodes: list[dict]) -> dict:
    """Pure: {'ok', 'kind': None|'update'|'node', 'detail', 'nodes': [...], 'warning'?} from the two
    API answers. 'warning' does not block: a terminated update, reported until the cluster moves on."""
    us = (update_status or {}).get('updateStatus') or {}
    stage = str(us.get('masterState') or (update_status or {}).get('updateStage') or '').upper()
    warning = _update_terminated(us, stage)
    if stage not in _UPDATE_IDLE and not warning:
        pct = us.get('percent'); ver = us.get('toVersion')
        detail = f'cluster self-update in progress' + (f' to {ver}' if ver else '') + (f', {pct}%' if pct not in (None, '') else '')
        return {'ok': False, 'kind': 'update', 'detail': detail, 'nodes': []}
    bad = [n for n in nodes or [] if (n.get('networkStatus') or 'UNKNOWN') != 'ONLINE']
    if bad:
        names = ', '.join(f"{n.get('lanIP') or n.get('uuid', '')[:8]} ({n.get('networkStatus') or 'UNKNOWN'})" for n in bad)
        return {'ok': False, 'kind': 'node', 'detail': f'node not online: {names}',
                'nodes': [{'lan_ip': n.get('lanIP'), 'status': n.get('networkStatus') or 'UNKNOWN', 'uuid': n.get('uuid')} for n in bad]}
    ok = {'ok': True, 'kind': None, 'detail': '', 'nodes': []}
    return dict(ok, warning=warning) if warning else ok


_PREFLIGHT_CACHE: dict[str, tuple[float, dict]] = {}


def preflight(hc: HyperCoreClient, cluster_id: str | None = None, max_age: float = 0) -> dict:
    """Ask the cluster (or reuse an answer younger than max_age seconds, for the dashboard)."""
    if cluster_id and max_age:
        hit = _PREFLIGHT_CACHE.get(cluster_id)
        if hit and time.monotonic() - hit[0] < max_age:
            return hit[1]
    try:
        status = hc.update_status()
    except HyperCoreError as e:              # the file is not part of the REST API; never block on it
        log.debug('update_status unavailable: %s', e)
        status = {}
    result = preflight_of(status, hc.list_nodes())
    if cluster_id:
        _PREFLIGHT_CACHE[cluster_id] = (time.monotonic(), result)
    return result


_PREFLIGHT_REFRESHING: set[str] = set()
_PREFLIGHT_LOCK = threading.Lock()


def preflight_cached(cluster_id: str, max_age: float = 60, client_factory=None) -> dict | None:
    """The last known pre-flight answer for the dashboard, without waiting for the cluster. A missing or
    stale answer is refreshed in a background thread (one per cluster at a time); until the first answer
    arrives this returns None. Asking the cluster live made /status take as long as the HyperCore login,
    which with a node down (timeouts per node) outlasted the dashboard's 3 s and hid the Backup tab."""
    hit = _PREFLIGHT_CACHE.get(cluster_id)
    if hit and time.monotonic() - hit[0] < max_age:
        return hit[1]
    with _PREFLIGHT_LOCK:
        if cluster_id in _PREFLIGHT_REFRESHING:
            return hit[1] if hit else None
        _PREFLIGHT_REFRESHING.add(cluster_id)

    def refresh():
        try:
            preflight((client_factory or client_for)(cluster_id), cluster_id)
        except Exception as e:  # noqa: BLE001 -- unreachable cluster: the next call tries again
            log.info('[%s] pre-flight for the dashboard failed: %s', cluster_id, e)
            _PREFLIGHT_CACHE[cluster_id] = (time.monotonic(), {'ok': True, 'kind': None, 'detail': '', 'nodes': [],
                                                               'unavailable': str(e)})
        finally:
            with _PREFLIGHT_LOCK:
                _PREFLIGHT_REFRESHING.discard(cluster_id)
    threading.Thread(target=refresh, name=f'preflight-{cluster_id[:8]}', daemon=True).start()
    return hit[1] if hit else None


def wait_until_clear(hc: HyperCoreClient, on_wait, max_hours: float | None = None, poll_seconds: int | None = None) -> dict:
    """Pre-flight, repeated until the cluster is idle or the wait is used up. on_wait(detail) is
    called whenever the reason changes. Returns the last pre-flight result (ok or not)."""
    deadline = time.monotonic() + (CFG.preflight_wait_hours if max_hours is None else max_hours) * 3600
    poll = CFG.preflight_poll_seconds if poll_seconds is None else poll_seconds
    last = None
    while True:
        pf = preflight(hc)
        if pf['ok']:
            return pf
        if pf['detail'] != last:
            on_wait(pf['detail'])
            last = pf['detail']
        if time.monotonic() >= deadline:
            return pf
        time.sleep(poll)


DEFERRED_HINT = {
    'update': 'The cluster is updating itself; the REST API is read-only until it finishes.',
    'node': 'HyperCore cannot create snapshots while a node is missing, so backups, exports and restores are '
            'blocked until the node is back. Replace the node as soon as possible, or contact Scale Computing '
            'support to have the missing node evicted from the cluster.',
}


def retry_transient(fn, what: str, attempts: int = 5, pause: float = 5.0):
    """Call fn(); repeat it after a growing pause when HyperCore answers with a transient error
    (HTTP 500: another task holds the VM or the node; the platform queues nothing and names
    nothing). Reading latestTaskTag first would not close the window, so the retry is the rule."""
    for i in range(attempts):
        try:
            return fn()
        except HyperCoreError as e:
            if not e.transient or i == attempts - 1:
                raise
            wait = pause * (i + 1)
            log.warning('%s: %s; retry %d/%d in %.0fs', what, e, i + 1, attempts - 1, wait)
            time.sleep(wait)


# ------------------------------------------------------------------ task poll
def wait_for_task(hc: HyperCoreClient, task_tag: str, on_progress) -> None:
    """Poll TaskTag until COMPLETE; raise on ERROR or timeout. on_progress(state, pct)
    is called whenever the percentage changes."""
    deadline = time.monotonic() + CFG.task_timeout_hours * 3600
    last_pct = -1
    while time.monotonic() < deadline:
        status = hc.task_status(task_tag)
        state = status.get('state', 'UNINITIALIZED')
        pct = status.get('progressPercent', 0)
        if pct != last_pct:
            on_progress(state, pct)
            last_pct = pct
        if state == 'COMPLETE':
            return
        if state == 'ERROR':
            detail = status.get('formattedMessage') or status.get('formattedDescription') or 'task reported ERROR'
            raise HyperCoreError(f'Task failed: {detail}')
        time.sleep(CFG.poll_interval_seconds)
    raise HyperCoreError(f'Task {task_tag} did not finish within {CFG.task_timeout_hours}h')


# ----------------------------------------------------------------------- plan
def run_timing(work_started: datetime, lock_wait: float = 0.0, copy: float = 0.0, end: datetime | None = None,
               synth: float = 0.0) -> dict:
    """Timing columns of a finished run (what backup durations are learned from): the active time
    since the cluster was clear, split into waiting for the proxy, copying, building a synthetic
    full and everything else."""
    active = max(0.0, ((end or _now()) - work_started).total_seconds())
    out = {'lock_wait_seconds': round(lock_wait, 1), 'copy_seconds': round(copy, 1),
           'overhead_seconds': round(max(0.0, active - lock_wait - copy - synth), 1)}
    if synth:
        out['synth_seconds'] = round(synth, 1)
    return out


def run_plan(plan_id: int, policy_id: int | None = None, occurrence=None, full: str | None = None) -> None:
    """Scheduler entry point: dispatch on the plan's mode. A policy run names its policy and occurrence,
    and for backups what its full rule says (see incremental.plan_point)."""
    plan = db.get_schedule(plan_id)
    if plan is None:
        log.warning('Plan %s no longer exists, skipping', plan_id)
        return
    if plan.get('vm_uuid') and db.is_proxy_vm(plan['cluster_id'], plan['vm_uuid']):
        # a VM registered as a proxy after its plan was made: never backed up (plans/PLAN-vuln-scan.md, key store)
        run_id = db.start_run(plan_id, policy_id, occurrence)
        db.update_run(run_id, status='SKIPPED', message=db.PROXY_NOT_BACKED_UP, finished_at=_now(), mode=plan.get('mode'))
        db.release_plan(plan_id)
        log.warning('Plan %s (%s): the VM is a backup proxy; paused', plan_id, plan.get('vm_name'))
        return
    if plan.get('mode') == 'incremental':
        import incremental
        incremental.run_incremental(plan_id, policy_id, occurrence, full)
    else:
        run_export(plan_id, policy_id, occurrence)


# --------------------------------------------------------------------- export
def run_export(schedule_id: int, policy_id: int | None = None, occurrence=None) -> None:
    """Entry point for the scheduler and the 'Run now' button."""
    sched = db.get_schedule(schedule_id)
    if sched is None:
        log.warning('Schedule %s no longer exists, skipping', schedule_id)
        return
    if not sched['enabled']:
        log.info('Schedule %s (%s) is disabled, skipping', schedule_id, sched['vm_name'])
        return
    if not sched.get('cluster_enabled', True):
        log.info('Schedule %s (%s): cluster is disabled, skipping', schedule_id, sched['vm_name'])
        return
    if db.is_run_active(schedule_id):
        log.warning('Schedule %s (%s) still has a run in progress, skipping', schedule_id, sched['vm_name'])
        return

    run_id = db.start_run(schedule_id, policy_id, occurrence)
    db.update_run(run_id, mode='export')
    folder = export_folder(sched['vm_name'], sched.get('vm_uuid'), datetime.now().strftime(TIMESTAMP_FMT))
    try:
        loc = location_for_schedule(sched)
    except HyperCoreError as e:
        db.update_run(run_id, status='ERROR', message=str(e), finished_at=_now())
        log.error('[run %s] %s', run_id, e)
        return
    base, tenant = loc['base'], loc['tenant']
    if is_nfs(base):
        msg = smb_only_error('Export mode')
        db.update_run(run_id, status='ERROR', message=msg, finished_at=_now())
        log.error('[run %s] %s', run_id, msg)
        return
    path_uri = build_path_uri(f"{base}/{folder}", loc['user'] or None, loc['password'] or None)
    db.update_run(run_id, export_path=f'{tenant}/{folder}')
    log.info('[run %s] Exporting %s to %s/%s', run_id, sched['vm_name'], tenant, folder)

    try:
        hc = client_for(sched['cluster_id'])
        pf = wait_until_clear(hc, lambda d: db.update_run(run_id, message=f'waiting for the cluster: {d}'))
        if not pf['ok']:
            db.update_run(run_id, status='SKIPPED', finished_at=_now(), message=f"Deferred: {pf['detail']}. {DEFERRED_HINT.get(pf['kind'], '')}".strip())
            log.warning('[run %s] deferred: %s', run_id, pf['detail'])
            return
        if base.lower().startswith('smb://') and loc['user']:
            ensure_smb_dir(base, loc['user'], loc['password'] or None)
        elif loc.get('prune_path'):
            Path(loc['prune_path']).mkdir(parents=True, exist_ok=True)
        work_started = _now()
        db.update_run(run_id, work_started_at=work_started)
        task_tag = retry_transient(lambda: hc.export_vm(sched['vm_uuid'], path_uri, compress=bool(sched['compress'])), 'export')
        db.update_run(run_id, task_tag=task_tag)
        copy_t0 = time.monotonic()
        wait_for_task(hc, task_tag, lambda state, pct: db.update_run(run_id, message=f'{state} {pct}%'))
        copy_s = time.monotonic() - copy_t0
    except HyperCoreError as e:
        db.update_run(run_id, status='ERROR', message=str(e), finished_at=_now())
        log.error('[run %s] Export failed: %s', run_id, e)
        return
    except Exception as e:  # never let a job crash the scheduler thread
        db.update_run(run_id, status='ERROR', message=f'Unexpected error: {e}', finished_at=_now())
        log.exception('[run %s] Unexpected error', run_id)
        return

    prune_msg = prune_old_exports(sched)
    end = _now()
    db.update_run(run_id, status='COMPLETE', finished_at=end, message=f'Export complete. {prune_msg}',
                  **run_timing(work_started, copy=copy_s, end=end))
    log.info('[run %s] Done. %s', run_id, prune_msg)


def resume_export(run_id: int) -> None:
    """Re-attach to an export whose monitoring thread died on a restart. The HyperCore
    task keeps running on the cluster independently of this service."""
    run = db.get_run(run_id)
    if run is None or run['status'] != 'RUNNING':
        return
    sched = db.get_schedule(run['schedule_id'])
    if sched is None:
        db.update_run(run_id, status='ERROR', finished_at=_now(), message='Interrupted by a restart; schedule no longer exists.')
        return
    try:
        hc = client_for(sched['cluster_id'])
        state = hc.task_status(run['task_tag']).get('state', 'UNINITIALIZED')
        if state == 'ERROR':
            db.update_run(run_id, status='ERROR', finished_at=_now(), message='Export task reported ERROR (detected after restart).')
            return
        if state == 'UNINITIALIZED':
            prune_msg = prune_old_exports(sched)
            db.update_run(run_id, status='COMPLETE', finished_at=_now(),
                          message='Resumed after restart; the cluster no longer tracks the task: assumed complete, '
                                  f'verify the export on the share. {prune_msg}')
            return
        if state in ('QUEUED', 'RUNNING'):
            wait_for_task(hc, run['task_tag'], lambda s, p: db.update_run(run_id, message=f'{s} {p}%'))
    except HyperCoreError as e:
        db.update_run(run_id, status='ERROR', message=str(e), finished_at=_now())
        return
    except Exception as e:
        db.update_run(run_id, status='ERROR', message=f'Unexpected error: {e}', finished_at=_now())
        log.exception('[run %s] Resume error', run_id)
        return
    prune_msg = prune_old_exports(sched)
    db.update_run(run_id, status='COMPLETE', finished_at=_now(), message=f'Export complete (resumed after restart). {prune_msg}')


# ------------------------------------------------------------------------ SMB
def smb_username(user: str | None) -> str:
    """Normalise a share username for the SMB client.

    Users save DOMAIN/user (HyperCore's form) or user@domain (UPN). smbprotocol wants
    DOMAIN\\user; some servers refuse the UPN form outright (seen on a Windows DC share),
    so both are rewritten to domain\\user. A name that already has a backslash is kept."""
    user = (user or '').strip()
    if '\\' in user:
        return user
    if '@' in user:
        name, _, domain = user.partition('@')
        return f'{domain}\\{name}' if domain else name
    if '/' in user:
        user = user.replace('/', '\\', 1)
    return user


def _smb_unc(base_uri: str) -> tuple[str, int]:
    parts = urlsplit(base_uri)
    server = parts.hostname
    port = parts.port or 445
    segments = [s for s in parts.path.split('/') if s]
    if not server or not segments:
        raise HyperCoreError(f"'{base_uri}' is not a valid SMB share path.")
    return '\\\\' + server + '\\' + '\\'.join(segments), port


def smb_list_dirs(base_uri: str, user: str, password: str | None) -> list[str]:
    """Subdirectory names of an SMB path, newest-name first (import browser)."""
    import smbclient
    unc, port = _smb_unc(base_uri)
    conn = {'username': smb_username(user), 'password': password, 'port': port}
    try:
        names = [e.name for e in smbclient.scandir(unc, **conn) if e.is_dir()]
    except Exception as e:  # noqa: BLE001 — any SMB error becomes a UI message
        raise HyperCoreError(f'Could not list {unc}: {e}') from e
    return sorted(names, reverse=True)


def export_folder(vm_name: str, vm_uuid: str | None, stamp: str) -> str:
    """`{safe_name}_{first 8 of the VM uuid}_YYYYMMDD-HHMMSS`: the tenant directory is shared by every cluster of
    the folder, so the name alone would let two clusters' VMs called "dc01" prune each other's exports."""
    short = re.sub(r'[^0-9A-Za-z]', '', vm_uuid or '')[:8]
    return f'{safe_name(vm_name)}_{short}_{stamp}' if short else f'{safe_name(vm_name)}_{stamp}'


def select_excess(dir_names, vm_name: str, retention: int, vm_uuid: str | None = None, own_legacy=()):
    """Which folders to delete: only this VM's `{safe_name}_{uuid8}_YYYYMMDD-HHMMSS` folders are candidates,
    sibling VMs (also a namesake on another cluster of the folder) are never touched; the newest `retention`
    are kept. A folder in the older `{safe_name}_YYYYMMDD-HHMMSS` form counts only when it is in
    `own_legacy` (recorded in this plan's own runs). Without vm_uuid: the old name-only rule."""
    stamp = r'\d{8}-\d{6}$'
    if vm_uuid:
        pattern = re.compile(re.escape(export_folder(vm_name, vm_uuid, '')) + stamp)
        legacy = re.compile(re.escape(safe_name(vm_name) + '_') + stamp)
        own = set(own_legacy or ())
        copies = [n for n in dir_names if pattern.match(n) or (n in own and legacy.match(n))]
        copies.sort(key=lambda n: n[-15:])                  # by timestamp: legacy and new names interleave
    else:
        pattern = re.compile(re.escape(safe_name(vm_name) + '_') + stamp)
        copies = sorted(n for n in dir_names if pattern.match(n))
    excess = copies[:-retention] if retention > 0 else []
    kept = min(len(copies), retention)
    return excess, kept


def _own_legacy(sched) -> set:
    """Export folder names recorded in this plan's runs (to recognise its exports from before the uuid suffix)."""
    try:
        return {p.rsplit('/', 1)[-1] for p in db.export_paths(sched['id'])}
    except Exception as e:                  # noqa: BLE001 -- no history: legacy folders are simply kept
        log.warning('export history of plan %s not readable: %s', sched.get('id'), e)
        return set()


def prune_old_exports(sched) -> str:
    """Delete the oldest export folders beyond the retention count. SMB locations are pruned
    over the protocol with the share's credentials; NFS through the share's mount path."""
    try:
        loc = location_for_schedule(sched)
    except HyperCoreError as e:
        return f'Pruning skipped: {e}'
    if loc.get('prune_path'):
        return _prune_via_mount(sched, loc)
    if urlsplit(loc['base']).scheme.lower() == 'smb':
        if not loc['user']:
            return 'Pruning skipped: the share has no username; add one or set a mount path.'
        return _prune_via_smb(sched, loc)
    return 'Pruning skipped (no mount path configured on the share).'


def _prune_via_mount(sched, loc) -> str:
    base = Path(loc['prune_path'])
    if not base.is_dir():
        return f'Pruning skipped: {base} is not accessible from this container.'
    names = [d.name for d in base.iterdir() if d.is_dir()]
    excess, kept = select_excess(names, sched['vm_name'], sched['retention'], sched.get('vm_uuid'), _own_legacy(sched))
    for name in excess:
        try:
            shutil.rmtree(base / name)
            log.info('Pruned old export %s', base / name)
        except OSError as e:
            return f'Pruning error on {name}: {e}'
    return f'Retention: kept {kept}, removed {len(excess)}.'


def _prune_via_smb(sched, loc) -> str:
    import smbclient
    from smbclient import shutil as smb_shutil
    try:
        unc_base, port = _smb_unc(loc['base'])
    except HyperCoreError as e:
        return f'Pruning skipped: {e}'
    conn = {'username': smb_username(loc['user']), 'password': loc['password'] or None, 'port': port}
    try:
        names = [e.name for e in smbclient.scandir(unc_base, **conn) if e.is_dir()]
    except Exception as e:  # noqa: BLE001
        return f'Pruning skipped: could not list {unc_base} over SMB: {e}'
    excess, kept = select_excess(names, sched['vm_name'], sched['retention'], sched.get('vm_uuid'), _own_legacy(sched))
    for name in excess:
        try:
            smb_shutil.rmtree(unc_base + '\\' + name, **conn)
            log.info('Pruned old export (SMB) %s\\%s', unc_base, name)
        except Exception as e:  # noqa: BLE001
            return f'Pruning error over SMB on {name}: {e}'
    return f'Retention (SMB): kept {kept}, removed {len(excess)}.'


# --------------------------------------------------------------------- import
def run_import(import_id: int) -> None:
    imp = db.get_import(import_id)
    if imp is None:
        log.warning('Import %s no longer exists, skipping', import_id)
        return
    log.info('[import %s] Importing from %s into %s', import_id, imp['source_uri'], imp['cluster_name'])
    try:
        if is_nfs(imp['source_uri']):
            raise HyperCoreError(smb_only_error('Import'))
        hc = client_for(imp['cluster_id'])
        if imp.get('smb_user') or imp.get('smb_pass_enc'):
            password = db.decrypt_password(imp['smb_pass_enc']) if imp['smb_pass_enc'] else None
            source_uri = build_path_uri(imp['source_uri'], imp['smb_user'], password)
        else:
            # the folder target's credentials go only into a URI inside that folder's own directory, never into
            # a source somebody typed elsewhere
            loc = location_for_cluster(imp['cluster_id'])
            if loc and under_location(imp['source_uri'], loc['base']):
                source_uri = build_path_uri(imp['source_uri'], loc['user'] or None, loc['password'] or None)
            else:
                source_uri = imp['source_uri']
        task_tag, created = hc.import_vm(source_uri, name=imp['target_name'] or None)
        db.update_import(import_id, task_tag=task_tag, created_uuid=created or None)
        wait_for_task(hc, task_tag, lambda state, pct: db.update_import(import_id, message=f'{state} {pct}%'))
    except HyperCoreError as e:
        db.update_import(import_id, status='ERROR', message=str(e), finished_at=_now())
        log.error('[import %s] Failed: %s', import_id, e)
        return
    except Exception as e:
        db.update_import(import_id, status='ERROR', message=f'Unexpected error: {e}', finished_at=_now())
        log.exception('[import %s] Unexpected error', import_id)
        return
    db.update_import(import_id, status='COMPLETE', finished_at=_now(), message='Import complete.')
    log.info('[import %s] Done', import_id)


def resume_import(import_id: int) -> None:
    imp = db.get_import(import_id)
    if imp is None or imp['status'] != 'RUNNING':
        return
    try:
        hc = client_for(imp['cluster_id'])
        state = hc.task_status(imp['task_tag']).get('state', 'UNINITIALIZED')
        if state == 'ERROR':
            db.update_import(import_id, status='ERROR', finished_at=_now(), message='Import task reported ERROR (detected after restart).')
            return
        if state == 'UNINITIALIZED':
            created = imp['created_uuid']
            exists = bool(created) and any(v['uuid'] == created for v in hc.list_vms())
            if exists:
                db.update_import(import_id, status='COMPLETE', finished_at=_now(), message='Import complete (confirmed by VM presence after restart).')
            else:
                db.update_import(import_id, status='ERROR', finished_at=_now(),
                                 message='Could not confirm import after restart: the task is no longer tracked and the new VM was not found.')
            return
        if state in ('QUEUED', 'RUNNING'):
            wait_for_task(hc, imp['task_tag'], lambda s, p: db.update_import(import_id, message=f'{s} {p}%'))
    except HyperCoreError as e:
        db.update_import(import_id, status='ERROR', message=str(e), finished_at=_now())
        return
    except Exception as e:
        db.update_import(import_id, status='ERROR', message=f'Unexpected error: {e}', finished_at=_now())
        log.exception('[import %s] Resume error', import_id)
        return
    db.update_import(import_id, status='COMPLETE', finished_at=_now(), message='Import complete (resumed after restart).')
