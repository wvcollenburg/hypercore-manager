"""
vulnscan.py — vulnerability scan, phase 2: each VM's inventory onto HCM (plans/PLAN-vuln-scan.md).

The proxy reads what is installed from read-only clones of a snapshot attached to its own VM; HCM stores the
result (vuln.inventories) and later matches it against vulnerability data. Two ways in:

- during a backup run (main path): the clones the backup attached anyway, after its copy and before they go.
  Bounded by the folder's time limit; a scan problem never fails or holds up the backup beyond that;
- a scan snapshot (fallback) for a VM whose last inventory is older than the folder's max age: only inside the
  folder's hours, never while backups need the proxy, one VM at a time per proxy, crash-consistent (the proxy's
  copy-on-write layer makes journal and registry-log replay harmless), a one-day retention deadline so it cannot
  squat if this installation vanishes, removed again on any failure.

Clones are detached only after the proxy confirmed the unmount: a read must never outlive its disks. When that
cannot be confirmed in time, the clones stay listed on the scan row and the sweep detaches them later.
Off by default, per folder (vuln.settings).
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

import db
import incremental
import jobs
import mitigations
import verifier
import vulnmatch
from hypercore import HyperCoreClient, HyperCoreError
from proxy_client import ProxyError

log = logging.getLogger('backup.vulnscan')

MIN_PROXY = (0, 7, 0)                 # POST /mounts with devices, GET /mounts/<id>/inventory
KEYS_PROXY = (0, 8, 0)                # the key store; POST /mounts with stored_keys_vm
CHECKS_PROXY = (0, 8, 0)              # POST /mounts/<id>/inventory with mitigation checks (registry, config lines)
MAX_CHECKS_PER_READ = 25              # the proxy's limit (proxy/checks.py)
SNAPSHOT_PREFIX = 'hcm-scan'
SNAPSHOT_RETAIN_DAYS = 1
RETRY_AFTER = timedelta(hours=20)     # a VM that could not be read is tried again the next night, not every tick
SWEEP_AFTER = timedelta(minutes=45)   # past the proxy's 30-minute idle unmount
UNMOUNT_POLL = 5
MOUNT_TIMEOUT = 300                   # the proxy waits up to 2 minutes for a clone to appear, then mounts
PROXY_TAG = 'hcm-proxy'

_tick_guard = threading.Lock()
_active: set[int] = set()             # scan ids running in this process (the sweep leaves them alone)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _version(v) -> tuple:
    try:
        return tuple(int(x) for x in str(v or '').split('.')[:3])
    except ValueError:
        return ()


def proxy_can_scan(proxy: dict) -> bool:
    return _version(proxy.get('version')) >= MIN_PROXY


def proxy_checks_for(cluster_id: str, vm_uuid: str, proxy: dict) -> list[dict]:
    """The VM's registry / configuration checks, for a proxy that answers them (0.8.0+); [] otherwise (they then stay
    'not checked yet' until a read on such a proxy)."""
    if _version(proxy.get('version')) < CHECKS_PROXY:
        return []
    uniq = {}
    for c in mitigations.proxy_checks(db.vm_mitigation_checks(cluster_id, vm_uuid)):
        uniq.setdefault(c['id'], c)
    return list(uniq.values())[:MAX_CHECKS_PER_READ]


def proxy_has_keys(proxy: dict) -> bool:
    """A proxy VM with a key store (0.8.0+): the scan may unlock BitLocker / LUKS with the keys stored there."""
    return _version(proxy.get('version')) >= KEYS_PROXY and bool((proxy.get('capabilities') or {}).get('keystore'))


def is_proxy_vm(vm: dict) -> bool:
    """Our own proxies are not scanned: their image is covered by the per-release CVE check."""
    return PROXY_TAG in [t.strip() for t in str(vm.get('tags') or '').split(',')]


def digest(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


# ------------------------------------------------------------------------------- reading
def _unmount(pc, mount_id: str, wait_s: float) -> bool:
    """Ask the proxy to unmount and wait until it has; False when that could not be confirmed in time (a
    read still running past its limit, or the proxy unreachable)."""
    for attempt in range(int(wait_s // UNMOUNT_POLL) + 1):
        if attempt:
            time.sleep(UNMOUNT_POLL)
        try:
            pc._request('DELETE', f'/mounts/{mount_id}', timeout=60)
            return True
        except ProxyError as e:
            if 'not found' in str(e):
                return True                                         # gone already (idle sweep, restart)
            last = e
    log.warning('mount %s not confirmed unmounted: %s', mount_id, last)
    return False


def _locked_text(v: dict) -> str:
    """One locked volume for the 'not scanned' line: with its BitLocker key ID(s), so the key can be looked up."""
    ids = ', '.join(v.get('key_ids') or [])
    reason = v.get('reason') if v.get('reason') not in (None, 'key needed') else ''
    return f"{v.get('name')} ({'; '.join(filter(None, [v.get('kind') or 'encrypted', ids and 'key ID ' + ids, reason]))})"


def _not_scanned_reason(notes: list[str], mount: dict) -> str:
    locked = [_locked_text(v) for v in mount.get('locked') or []]
    if locked:
        return 'encrypted volume(s) without a key: ' + ', '.join(locked)
    return '; '.join(notes) or 'no operating system found'


def read_clones(pc, clone_uuids: list[str], seconds: int, on_mount=None, stored_keys_vm: str | None = None,
                checks: list[dict] | None = None) -> dict:
    """Mount the clones on the proxy, read the inventory, unmount. Returns {status, inventory, notes, detail,
    unmounted}; never raises. status: ok | partial (read, with notes) | not_scanned (nothing readable, detail
    says why) | error. unmounted False = the clones must not be detached yet. stored_keys_vm: the VM's uuid, for
    a proxy with a key store (the mount then serves the inventory only). checks: mitigation checks the proxy answers
    (mitigations.proxy_checks); their answers come back as check_results, apart from the inventory."""
    out = {'status': 'error', 'inventory': None, 'notes': [], 'detail': None, 'unmounted': True, 'check_results': None}
    body = {'devices': clone_uuids}
    if stored_keys_vm:
        body['stored_keys_vm'] = stored_keys_vm
    try:
        mount = pc._request('POST', '/mounts', json=body, timeout=MOUNT_TIMEOUT)
    except ProxyError as e:
        if e.payload.get('locked'):
            out.update(status='not_scanned', detail=_not_scanned_reason([], e.payload))
        elif e.kind == 'unreachable':
            # a timeout may leave a mount behind whose id we never got: the clones wait for the sweep
            out.update(detail=str(e), unmounted=False)
        else:
            out.update(status='not_scanned' if 'no filesystem' in str(e).lower() else 'error', detail=str(e))
        return out
    mid = mount['id']
    if on_mount:
        on_mount(mid)
    try:
        if checks:
            inv = pc._request('POST', f'/mounts/{mid}/inventory', json={'seconds': seconds, 'checks': checks}, timeout=seconds + 120)
            out['check_results'] = inv.get('checks') or {}
        else:
            inv = pc._request('GET', f'/mounts/{mid}/inventory', params={'seconds': seconds}, timeout=seconds + 120)
        systems, notes = inv.get('systems') or [], list(inv.get('notes') or [])
        notes += [f"encrypted volume without a key: {_locked_text(v)}" for v in mount.get('locked') or []]
        out['notes'] = notes
        if systems:
            out.update(status='partial' if notes else 'ok', inventory={'systems': systems})
        else:
            out.update(status='not_scanned', detail=_not_scanned_reason(notes, mount))
    except ProxyError as e:
        out['detail'] = str(e)
    finally:
        out['unmounted'] = _unmount(pc, mid, seconds + 120)
    return out


def record(scan_id: int, cluster_id: str, vm_uuid: str, res: dict, started: float) -> str:
    """Store a read's result on its scan row; returns a short text for the run message."""
    fields = {'status': res['status'], 'notes': res['notes'] or None, 'detail': res['detail'],
              'finished_at': _now(), 'duration_s': round(time.monotonic() - started, 1)}
    if res.get('check_results') is not None:
        fields['check_results'] = res['check_results']
    text = f"inventory not read ({res['status']}: {res['detail']})"
    if res['inventory']:
        inv_id, new = db.store_inventory(cluster_id, vm_uuid, digest(res['inventory']), res['inventory'])
        fields['inventory_id'] = inv_id
        text = describe(res['inventory']) + ('' if new else ', unchanged')
        if new:
            vulnmatch.kick()
    if res['unmounted']:
        fields['mount_id'] = None
    db.update_scan(scan_id, **fields)
    return text


def describe(inventory: dict) -> str:
    parts = []
    for s in inventory.get('systems') or []:
        if s.get('kind') == 'windows':
            os_ = s.get('os') or {}
            parts.append(f"{os_.get('ProductName') or 'Windows'} {os_.get('CurrentBuild') or ''}.{os_.get('UBR') or ''}, "
                         f"{len(s.get('apps') or [])} programs")
        else:
            parts.append(f"{(s.get('os') or {}).get('PRETTY_NAME') or s.get('kind') or 'Linux'}, "
                         f"{s.get('package_count') or 0} packages")
    return 'inventory read: ' + '; '.join(parts)


# ------------------------------------------------------------------------------- main path: a backup run
def scan_in_backup(plan: dict, run_id: int, vm: dict, proxy: dict, pc, devices: list[dict], clones: list[str],
                   unchanged: bool) -> tuple[str | None, list[str]]:
    """Called by a backup run between its copy and the clone cleanup. Returns (text for the run message or None,
    clones that must stay attached for now). Never raises."""
    try:
        st = db.scan_settings_for_cluster(plan['cluster_id'])
        if not st['enabled'] or is_proxy_vm(vm):
            return None, []
        if not proxy_can_scan(proxy):
            return f"vulnerability scan skipped: proxy {proxy.get('name')} runs {proxy.get('version')}, needs 0.7.0", []
        if not proxy_has_keys(proxy) and _key_proxy_waits(plan['cluster_id'], vm['uuid']):
            # encrypted, and this proxy holds no keys: the scan-snapshot path reads it on a proxy that does
            return None, []
        checks = proxy_checks_for(plan['cluster_id'], vm['uuid'], proxy)
        if unchanged:
            # no block changed since the last point: the inventory cannot have changed, nor the checks' answers; a check
            # added since then still needs a read
            prev = db.last_scan(plan['cluster_id'], vm['uuid'], read_only=True)
            answered = (prev or {}).get('check_results') or {}
            if prev and prev.get('inventory_id') and all(c['id'] in answered for c in checks):
                sid = db.start_scan(plan['cluster_id'], vm['uuid'], vm.get('name'), 'backup', run_id, proxy['id'], tags=vm_tags(vm))
                db.update_scan(sid, status='unchanged', inventory_id=prev['inventory_id'], finished_at=_now(), duration_s=0,
                               **({'check_results': answered} if answered else {}))
                return None, []
        disks = [c for d, c in zip(devices, clones) if d['type'] in HyperCoreClient.DISK_TYPES]
        if not disks:
            return None, []
        started = time.monotonic()
        sid = db.start_scan(plan['cluster_id'], vm['uuid'], vm.get('name'), 'backup', run_id, proxy['id'], tags=vm_tags(vm))
        _active.add(sid)
        try:
            res = read_clones(pc, disks, int(st['time_limit_seconds']), on_mount=lambda mid: db.update_scan(sid, mount_id=mid),
                              stored_keys_vm=vm['uuid'] if proxy_has_keys(proxy) else None, checks=checks)
            text = record(sid, plan['cluster_id'], vm['uuid'], res, started)
        finally:
            _active.discard(sid)
        if not res['unmounted']:
            db.update_scan(sid, leftover_clones=list(clones))
            return f'{text}; the disks stay attached until the proxy has let go of them', list(clones)
        return text, []
    except Exception as e:                              # noqa: BLE001 — the backup goes on regardless
        log.warning('[run %s] vulnerability scan failed', run_id, exc_info=True)
        return f'vulnerability scan failed: {e}', []


def _key_proxy_waits(cluster_id: str, vm_uuid: str) -> bool:
    """The VM's last scan met an encrypted volume without a key, and the cluster has a proxy with a key store."""
    last = db.last_scans([cluster_id]).get((cluster_id, vm_uuid)) or {}
    return bool(last.get('locked')) and any(proxy_has_keys(p) for p in db.get_proxies(cluster_id, enabled_only=True))


# ------------------------------------------------------------------------------- fallback: a scan snapshot
def vm_tags(vm: dict) -> list[str]:
    """A HyperCore VM's tags ('a,b'): kept with the scan, for mutes on every VM with a tag."""
    return sorted({t.strip() for t in str((vm or {}).get('tags') or '').split(',') if t.strip()})


def scan_with_snapshot(cluster_id: str, vm: dict, proxy: dict, seconds: int, hc=None) -> int | None:
    """Snapshot, clone, read, clean up, for one VM. The caller holds the proxy's lock. Returns the scan id, or
    None when the VM is busy (a backup or restore holds it; it is tried again on a later tick)."""
    hc = hc or jobs.client_for(cluster_id)
    vlock = incremental.vm_lock(cluster_id, vm['uuid'])
    if not vlock.acquire(blocking=False):
        return None
    pc = incremental.proxy_client_for(proxy)
    sid = db.start_scan(cluster_id, vm['uuid'], vm.get('name'), 'snapshot', None, proxy['id'], tags=vm_tags(vm))
    _active.add(sid)
    started = time.monotonic()
    snap_uuid, clones, res = None, [], None
    try:
        label = f"{SNAPSHOT_PREFIX}-{vm['uuid'][:8]}-{time.strftime('%Y%m%d-%H%M%S')}"
        snap = incremental.take_snapshot(hc, vm['uuid'], label, quiesce=False, retain_days=SNAPSHOT_RETAIN_DAYS)
        snap_uuid = snap['uuid']
        db.update_scan(sid, snapshot_uuid=snap_uuid)
        for dev in hc.backup_devices(vm):
            if dev['type'] not in HyperCoreClient.DISK_TYPES:
                continue
            clones.append(incremental.clone_onto(hc, dev['uuid'], snap_uuid, proxy['vm_uuid'],
                                                 incremental.device_capacity(dev), read_only=True))
            db.update_scan(sid, leftover_clones=clones)
        if not clones:
            res = {'status': 'not_scanned', 'inventory': None, 'notes': [], 'detail': 'the VM has no disk', 'unmounted': True}
        else:
            res = read_clones(pc, clones, seconds, on_mount=lambda mid: db.update_scan(sid, mount_id=mid),
                              stored_keys_vm=vm['uuid'] if proxy_has_keys(proxy) else None,
                              checks=proxy_checks_for(cluster_id, vm['uuid'], proxy))
        record(sid, cluster_id, vm['uuid'], res, started)
    except Exception as e:                              # noqa: BLE001
        log.warning('scan snapshot of %s failed', vm.get('name'), exc_info=True)
        db.update_scan(sid, status='error', detail=str(e), finished_at=_now(), duration_s=round(time.monotonic() - started, 1))
    finally:
        try:
            if res is None or res['unmounted']:         # otherwise the sweep finishes once the proxy let go
                left = incremental._delete_clones(hc, clones) if clones else []
                db.update_scan(sid, leftover_clones=left)
                if snap_uuid and not left:
                    incremental._safe_delete_snapshot(hc, snap_uuid, 'scan')
                    if not hc.get_snapshot(snap_uuid):
                        db.update_scan(sid, snapshot_uuid=None)
        except Exception:                               # noqa: BLE001 — the row still lists what is left
            log.warning('scan %s: cleanup failed', sid, exc_info=True)
        _active.discard(sid)
        vlock.release()
    return sid


def due_vms(vms: list[dict], last: dict, cluster_id: str, max_age_days: int, now: datetime) -> list[dict]:
    """VMs whose newest read is older than max_age_days (or that were never read), not tried in the last
    RETRY_AFTER, oldest first; no proxies. A VM with a daily backup stays fresh through its backups.
    An encrypted VM last seen locked is retried here too, on a proxy with a key store; its backups then skip
    the read (_key_proxy_waits), so a key added in between is used by the next retry or a "scan now"."""
    out = []
    for vm in vms:
        if is_proxy_vm(vm):
            continue
        seen = last.get((cluster_id, vm['uuid'])) or {}
        if seen.get('read') and seen['read'] > now - timedelta(days=max_age_days):
            continue
        if seen.get('tried') and seen['tried'] > now - RETRY_AFTER:
            continue
        out.append((seen.get('read') or datetime.min.replace(tzinfo=timezone.utc), vm))
    out.sort(key=lambda x: x[0])
    return [vm for _, vm in out]


def tick(now: datetime | None = None, scan=None) -> int:
    """Every 10 minutes: scan snapshots for due VMs, inside each folder's hours, one VM at a time per idle
    proxy. Ticks never overlap. Returns how many VMs were scanned."""
    if not _tick_guard.acquire(blocking=False):
        return 0
    try:
        sweep()
        done = 0
        for folder_id in db.scan_folders():
            try:
                done += _tick_folder(folder_id, now or _now(), scan or scan_with_snapshot)
            except Exception:                           # noqa: BLE001 — one folder must not stop the others
                log.exception('scan tick for folder %s failed', folder_id)
        return done
    finally:
        _tick_guard.release()


def _tick_folder(folder_id, now: datetime, scan) -> int:
    st = db.scan_settings(folder_id)
    if not st['enabled'] or int(st['max_age_days'] or 0) <= 0:
        return 0
    done = 0
    for cl in db.folder_clusters(folder_id):
        if cl['role'] == 'dr':
            continue                                    # replicas of VMs scanned on their own cluster
        cid = cl['cluster_id']
        left = verifier.hours_left(now, cl.get('timezone'), st['hours_from'], st['hours_until'])
        if left is None or verifier.backup_busy([cid], folder_id, now):
            continue
        proxies = [p for p in db.get_proxies(cid, enabled_only=True) if p.get('vm_uuid') and proxy_can_scan(p)]
        if not proxies:
            continue
        proxies.sort(key=lambda p: not proxy_has_keys(p))     # proxies with a key store first
        hc = jobs.client_for(cid)
        last = db.last_scans([cid])
        due = due_vms(hc.list_vms_full(), last, cid, int(st['max_age_days']), now)
        deadline = time.monotonic() + left * 3600
        for vm in due:
            if time.monotonic() > deadline or verifier.backup_busy([cid], folder_id, _now()):
                break
            # an encrypted VM waits for a proxy with a key store; another proxy would only find it locked again
            fits = [p for p in proxies if proxy_has_keys(p)] if (last.get((cid, vm['uuid'])) or {}).get('locked') \
                and any(proxy_has_keys(p) for p in proxies) else proxies
            proxy = next((p for p in fits if not incremental.proxy_lock(p['id']).locked()), None)
            if proxy is None:
                continue
            lock = incremental.proxy_lock(proxy['id'])
            if not lock.acquire(blocking=False):
                break
            try:
                scan(cid, vm, incremental.ensure_reachable(db.get_proxy(proxy['id'], with_secret=True)),
                     int(st['time_limit_seconds']), hc)
                done += 1
            except Exception:                           # noqa: BLE001
                log.exception('scan of %s failed', vm.get('name'))
            finally:
                lock.release()
    return done


# ------------------------------------------------------------------------------- cleanup
def sweep(now: datetime | None = None) -> int:
    """Finish what a scan left behind: a mount not confirmed gone, clones not detached, a scan snapshot, a row
    still 'running' after a restart. Waits SWEEP_AFTER so the proxy's own idle unmount came first."""
    now = now or _now()
    fixed = 0
    for s in db.open_scans():
        if s['status'] == 'running' and s['id'] in _active:
            continue
        if (s.get('finished_at') or s['started_at']) > now - SWEEP_AFTER:
            continue
        try:
            hc = jobs.client_for(s['cluster_id'])
            if s.get('mount_id') and s.get('proxy_id'):
                proxy = db.get_proxy(s['proxy_id'], with_secret=True)
                if proxy and not _unmount(incremental.proxy_client_for(proxy), s['mount_id'], 0):
                    continue                            # still held: the clones stay until it lets go
            left = incremental._delete_clones(hc, list(s.get('leftover_clones') or []))
            if s.get('snapshot_uuid'):
                incremental._safe_delete_snapshot(hc, s['snapshot_uuid'], 'scan')
            fields = {'mount_id': None, 'leftover_clones': left}
            if not s.get('snapshot_uuid') or not hc.get_snapshot(s['snapshot_uuid']):
                fields['snapshot_uuid'] = None
            if s['status'] == 'running':
                fields.update(status='error', detail='interrupted (HCM restarted during the scan)', finished_at=now)
            db.update_scan(s['id'], **fields)
            fixed += 1
        except (HyperCoreError, incremental.IncrementalError, ProxyError) as e:
            log.warning('scan %s: cleanup failed: %s', s['id'], e)
    return fixed

