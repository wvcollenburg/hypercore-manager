"""
incremental.py — orchestration of proxy-based incremental backups.

One run of an incremental plan:
  1. anchor snapshot of the VM (quiesced, no replication), serials per device
  2. clone every disk, the NVRAM and the vTPM read-only onto the proxy's VM
  3. changed-block map per device: snapDiff(previous serial -> anchor serial), or the allocation
     map (from serial 0) for a full
  4. one proxy job writes the point (full or delta) onto the target; progress -> run.message
  5. point recorded, chain advanced, clones removed, previous anchor removed; retention applied
  6. on any failure: clones removed, the new anchor removed, previous anchor kept; run ERROR

A missing previous anchor (deleted by hand, VM re-created) turns the run into a full with a
visible note instead of failing, as Veeam does. A new full starts a new chain; the old chain
retires and its points expire through the same retention.

Rules from the field that shape the sequence (see the HyperCore backup SDK notes):
- a disk whose capacity changed since the previous point is copied in full inside the delta point:
  snapDiff reports nothing for a grown region, so the diff alone would silently omit it
- every mutation on a VM is serialised per VM (one task per object on HyperCore) and repeated after
  a transient 500, which is how the platform says "something else holds this VM"
- the anchor carries a retention deadline so it cannot squat forever if this installation vanishes
- a run first checks that the cluster is not updating itself and no node is missing
"""
from __future__ import annotations

import ipaddress
import logging
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

import cluster_registry
import config as cfg_module
import db
import jobs
import manifest_names
from hypercore import HyperCoreClient, HyperCoreError
from proxy_client import ProxyClient, ProxyError, match_vm_by_macs
import vulnscan                                         # noqa: E402 — imports this module back; used at call time only

log = logging.getLogger('backup.incremental')
CFG = cfg_module.load()
MiB = 1 << 20
ANCHOR_PREFIX = 'hcm-backup'


class IncrementalError(Exception):
    pass


_PROXY_LOCKS: dict[int, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def proxy_lock(proxy_id: int) -> threading.Lock:
    """One backup or restore at a time per proxy: the proxy VM cannot be snapshotted (restores)
    while read-only clones (backups) are attached to it."""
    with _LOCKS_GUARD:
        return _PROXY_LOCKS.setdefault(proxy_id, threading.Lock())


_VM_LOCKS: dict[tuple[str, str], threading.Lock] = {}


def vm_lock(cluster_id: str, vm_uuid: str) -> threading.Lock:
    """One run at a time per VM: HyperCore allows one task per VM, so two plans on the same VM
    (or a plan and a restore of it) must not snapshot or clone at the same moment."""
    with _LOCKS_GUARD:
        return _VM_LOCKS.setdefault((str(cluster_id), vm_uuid), threading.Lock())


def make_way(proxy_id: int, what: str) -> None:
    """Backups and restores go before planned verification: stop a verification running on the proxy."""
    try:
        import verifier
        verifier.make_way(proxy_id, what)
    except Exception:                                   # noqa: BLE001 — never block the backup over this
        log.warning('could not stop the verification on proxy %s', proxy_id, exc_info=True)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ------------------------------------------------------------------ proxies
def proxy_client_for(proxy: dict) -> ProxyClient:
    return ProxyClient(proxy['url'], proxy.get('token') or '', tls_fingerprint=proxy.get('tls_fingerprint'),
                       tls_verify=bool(proxy.get('tls_verify')))


# A proxy VM lives in DHCP; HyperCore Manager is the fixed point and the connection is one-way
# (HCM -> proxy, no firewall opening towards HCM). When a proxy no longer answers at its registered
# address, the address it has now is read from HyperCore (the guest agent reports the VM's IPv4
# addresses) and the registration follows it, but only when the proxy at the new address presents
# the pinned certificate and accepts the token. A URL with a DNS name is left alone: there the
# customer's DNS manages the address.
_MOVED_KINDS = ('unreachable', 'wrong_certificate')


def relocatable(proxy: dict) -> bool:
    if proxy.get('kind') == 'local' or not proxy.get('vm_uuid') or not proxy.get('tls_fingerprint'):
        return False
    u = urlparse(proxy.get('url') or '')
    if u.scheme != 'https' or not u.hostname:
        return False
    try:
        ipaddress.ip_address(u.hostname)
    except ValueError:
        return False
    return True


def vm_ipv4_addresses(vm: dict) -> list[str]:
    """The VM's IPv4 addresses as the guest agent reports them, link-local and loopback left out."""
    out = []
    for n in vm.get('netDevs') or []:
        for ip in n.get('ipv4Addresses') or []:
            if ip and not ip.startswith('127.') and not ip.startswith('169.254.') and ip not in out:
                out.append(ip)
    return out


def relocate_proxy(proxy: dict, hc: HyperCoreClient | None = None, client_factory=None) -> dict:
    """Find a proxy that no longer answers at its registered URL at the address its VM has now.
    Returns {'moved': True, 'from', 'to', 'identity'} after updating the registration, or
    {'moved': False, 'detail'} with the reason it stayed where it was."""
    if not relocatable(proxy):
        return {'moved': False, 'detail': None}
    client_factory = client_factory or (lambda url: ProxyClient(url, proxy.get('token') or '', tls_fingerprint=proxy['tls_fingerprint'], timeout=10))
    u = urlparse(proxy['url'])
    try:
        hc = hc or jobs.client_for(proxy['cluster_id'])
        addrs = vm_ipv4_addresses(hc.get_vm(proxy['vm_uuid']))
    except HyperCoreError as e:
        return {'moved': False, 'detail': f'could not read the address of its VM from HyperCore: {e}'}
    candidates = [a for a in addrs if a != u.hostname]
    if not candidates:
        if addrs:
            return {'moved': False, 'detail': 'its VM still reports this address'}
        return {'moved': False, 'detail': 'its VM reports no IP address (powered off, or the guest agent is not running)'}
    tried = []
    for a in candidates:
        url = f"https://{a}{f':{u.port}' if u.port else ''}"
        try:
            ident = client_factory(url).identity()      # pin check + token: only this proxy passes both
        except ProxyError as e:
            tried.append(f'{a}: {e}')
            continue
        try:
            db.update_proxy(proxy['id'], url=url, status='ok', status_detail=None)
        except Exception as e:                          # noqa: BLE001 — e.g. a stale registration holding that URL
            return {'moved': False, 'detail': f'found at {url} but the registration could not be updated: {e}'}
        log.warning('proxy %s (%s) moved from %s to %s', proxy['id'], proxy.get('name'), proxy['url'], url)
        old = proxy['url']
        proxy['url'] = url
        return {'moved': True, 'from': old, 'to': url, 'identity': ident}
    return {'moved': False, 'detail': 'its VM reports ' + '; '.join(tried)}


def ensure_reachable(proxy: dict, hc: HyperCoreClient | None = None) -> dict:
    """Before work goes to a proxy: if it does not answer at its URL and may have moved, follow it.
    Never raises; a proxy that cannot be found is returned unchanged and the work reports the
    usual 'unreachable' error."""
    if not relocatable(proxy):
        return proxy
    try:
        ProxyClient(proxy['url'], proxy.get('token') or '', tls_fingerprint=proxy['tls_fingerprint'], timeout=10).health()
        return proxy
    except ProxyError as e:
        if e.kind not in _MOVED_KINDS:
            return proxy
    try:
        r = relocate_proxy(proxy, hc)
    except Exception as e:                              # noqa: BLE001 — a lookup must never break the run itself
        log.warning('proxy %s: looking up its new address failed: %s', proxy.get('id'), e)
        return proxy
    if not r['moved'] and r.get('detail'):
        log.warning('proxy %s unreachable at %s; %s', proxy.get('id'), proxy['url'], r['detail'])
    return proxy


def pick_proxy(cluster_id: str) -> dict:
    """An enabled proxy of the cluster that knows its own VM: an idle one before a busy one, then
    least recently used first. Follows the proxy to a new address when its VM got one."""
    candidates = [p for p in db.get_proxies(cluster_id, enabled_only=True) if p.get('vm_uuid')]
    if not candidates:
        raise IncrementalError('no enabled backup proxy with a known VM is registered for this cluster')
    candidates.sort(key=lambda p: (proxy_lock(p['id']).locked(), p.get('last_seen_at') or datetime.min.replace(tzinfo=timezone.utc)))
    chosen = candidates[0]
    db.update_proxy(chosen['id'], last_seen_at=_now())          # rotate: the next job goes to another proxy
    return ensure_reachable(db.get_proxy(chosen['id'], with_secret=True))


def probe_proxy(proxy_id: int, hc: HyperCoreClient | None = None) -> dict:
    """Contact the proxy, record its status and version, and (re)detect its VM by MAC address."""
    p = db.get_proxy(proxy_id, with_secret=True)
    if not p:
        raise IncrementalError('proxy not found')
    if p['url'].startswith('https://') and not p.get('tls_fingerprint') and not p.get('tls_verify'):
        # first contact: pin the certificate the proxy presents now (trust on first use)
        try:
            from proxy_client import certificate_fingerprint
            fp = certificate_fingerprint(p['url'])
            db.update_proxy(proxy_id, tls_fingerprint=fp)
            p['tls_fingerprint'] = fp
        except Exception as e:                      # noqa: BLE001
            db.update_proxy(proxy_id, status='error', status_detail=f'could not read the proxy certificate: {e}')
            return {'ok': False, 'error': f'could not read the proxy certificate: {e}'}
    moved = None
    try:
        ident = proxy_client_for(p).identity()
    except ProxyError as e:
        r = relocate_proxy(p, hc) if e.kind in _MOVED_KINDS else {'moved': False, 'detail': None}
        if not r['moved']:
            detail = f"{e}; {r['detail']}" if r.get('detail') else str(e)
            db.update_proxy(proxy_id, status='error', status_detail=detail)
            return {'ok': False, 'error': detail}
        ident, moved = r['identity'], {'from': r['from'], 'to': r['to']}
    fields = {'status': 'ok', 'status_detail': None, 'last_seen_at': _now(), 'version': ident.get('version'),
              'capabilities': ident.get('capabilities')}
    if p.get('tls_fingerprint') and ident.get('tls_fingerprint') and ident['tls_fingerprint'] != p['tls_fingerprint']:
        fields['status'] = 'error'
        fields['status_detail'] = 'the proxy reports a different certificate than the one pinned; re-register it if it was reinstalled'
    detected = None
    macs = [m['mac'] for m in ident.get('macs', [])]
    if macs:
        try:
            hc = hc or jobs.client_for(p['cluster_id'])
            vm = match_vm_by_macs(macs, hc.list_vms_full())
            if vm:
                detected = {'uuid': vm['uuid'], 'name': vm['name']}
                fields['vm_uuid'] = vm['uuid']
        except HyperCoreError as e:
            fields['status_detail'] = f'proxy reachable; VM detection failed: {e}'
    if not detected and not p.get('vm_uuid'):
        fields['status'] = 'error'
        fields['status_detail'] = 'proxy reachable but none of its MAC addresses belongs to a VM on this cluster'
    db.update_proxy(proxy_id, **fields)
    return {'ok': fields['status'] == 'ok', 'identity': ident, 'vm': detected, 'detail': fields['status_detail'], 'moved': moved}


# ------------------------------------------------------------------ helpers
def remove_proxy_vm(hc: HyperCoreClient, vm_uuid: str) -> str:
    """Power off and delete the VM a proxy ran on, as part of removing the proxy.

    Only a VM that HyperCore Manager deployed goes (it carries the hcm-proxy tag): a proxy
    container on a VM that does other things is the administrator's to delete. The stop is a
    hard power-off; the VM holds nothing but the container and its certificate, and the
    dashboard waits for the answer. Returns 'deleted', or 'not_found' when the VM is gone already."""
    vm = next((v for v in hc.list_vms_full() if v.get('uuid') == vm_uuid), None)
    if not vm:
        return 'not_found'
    tags = [t.strip() for t in str(vm.get('tags') or '').split(',')]
    if 'hcm-proxy' not in tags:
        raise IncrementalError(f"VM '{vm.get('name')}' has no hcm-proxy tag, so HyperCore Manager did not deploy it and it may do "
                               "more than run the proxy; the registration is removed, delete the VM in HyperCore yourself")
    if (vm.get('state') or '').upper() != 'SHUTOFF':
        tag = hc.vm_action(vm_uuid, 'STOP')
        if tag:
            wait_task(hc, tag, 'power off', 25)
    tag = hc.delete_vm(vm_uuid)
    if tag:
        wait_task(hc, tag, 'delete VM', 25)
    return 'deleted'


def task_message(st: dict) -> str:
    """A task's message with its parameters filled in. HyperCore sends messages as templates with %@
    placeholders ("Unable to replicate vm %@ to remote connection %@ ...") plus messageParameters."""
    for text_key, params_key in (('formattedMessage', 'messageParameters'), ('formattedDescription', 'descriptionParameters')):
        text = st.get(text_key) or ''
        if text:
            for p in st.get(params_key) or []:
                text = text.replace('%@', str(p), 1)
            return text.replace('%@', '?')
    return 'task ERROR'


def wait_task(hc: HyperCoreClient, task_tag: str, what: str, timeout: float = 600) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = hc.task_status(task_tag)
        if st.get('state') == 'COMPLETE':
            return
        if st.get('state') == 'ERROR':
            raise IncrementalError(f'{what} failed: {task_message(st)}')
        time.sleep(2)
    raise IncrementalError(f'{what} did not finish within {timeout:.0f}s')


def wait_snapshot(hc: HyperCoreClient, snap_uuid: str, timeout: float = 120) -> dict:
    """A snapshot task can complete without producing a snapshot (seen when clones were attached);
    the object must be CREATED before it is usable."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        s = hc.get_snapshot(snap_uuid)
        if s and s.get('state') == 'CREATED':
            return s
        time.sleep(1)
    raise IncrementalError('snapshot was not created (the VM may have read-only clones attached, or the account lacks rights)')


def _safe_delete_snapshot(hc, snap_uuid, what='anchor'):
    if not snap_uuid:
        return
    try:
        tag = jobs.retry_transient(lambda: hc.delete_snapshot(snap_uuid), f'delete {what} snapshot')
        if tag:
            wait_task(hc, tag, f'delete {what} snapshot', 300)
    except (HyperCoreError, IncrementalError) as e:
        log.warning('could not delete %s snapshot %s: %s', what, snap_uuid, e)


def take_snapshot(hc: HyperCoreClient, vm_uuid: str, label: str, quiesce: bool, retain_days: float | None = None) -> dict:
    """Create a snapshot, repeating the request after a transient 500 (another task on the VM),
    wait for its task and for the object to be CREATED. Returns the snapshot record."""
    tag, snap_uuid = jobs.retry_transient(lambda: hc.create_snapshot(vm_uuid, label, quiesce=quiesce, retain_days=retain_days), 'snapshot')
    wait_task(hc, tag, 'snapshot', 600)
    return wait_snapshot(hc, snap_uuid)


def clone_onto(hc: HyperCoreClient, device_uuid: str, snap_uuid: str, target_vm: str, capacity: int, **kw) -> str:
    """Clone a snapshot's device onto a VM with the same transient-500 retry; returns the new device uuid."""
    tag, clone_uuid = jobs.retry_transient(lambda: hc.clone_device(device_uuid, snap_uuid, target_vm, capacity, **kw), 'clone')
    wait_task(hc, tag, 'clone', 600)
    return clone_uuid


def resized_devices(devices: list[dict], prev_definition: dict | None) -> dict[str, tuple[int, int]]:
    """Disks whose capacity differs from the previous point's definition: uuid -> (old, new).
    snapDiff says nothing about a grown region, so such a disk gets a full inside the delta."""
    prev = {b.get('uuid'): int(b.get('capacity') or 0) for b in (prev_definition or {}).get('blockDevs', []) if b.get('uuid')}
    out = {}
    for d in devices:
        if d.get('type') in HyperCoreClient.DISK_TYPES and d['uuid'] in prev and prev[d['uuid']] != int(d.get('capacity') or 0):
            out[d['uuid']] = (prev[d['uuid']], int(d.get('capacity') or 0))
    return out


def _delete_clones(hc, clone_uuids: list[str], attempts: int = 4) -> list[str]:
    """Detach clones from the proxy VM. HyperCore occasionally answers "timed out waiting for CV
    refresh" right after heavy I/O on a device; a short retry clears it. Returns the uuids that
    could not be removed (kept in chain.active_clones for the sweep)."""
    failed = []
    for u in clone_uuids:
        last = None
        for i in range(attempts):
            try:
                tag = hc.delete_block_device(u)
                if tag:
                    wait_task(hc, tag, 'detach clone', 300)
                last = None
                break
            except (HyperCoreError, IncrementalError) as e:
                last = e
                time.sleep(5 * (i + 1))
        if last is not None:
            log.warning('could not detach clone %s after %d attempts: %s', u, attempts, last)
            failed.append(u)
    return failed


def _target_for(plan) -> tuple[dict, dict]:
    """(share row with secret, location) for the plan's cluster, or raise."""
    share = db.share_for_cluster(plan['cluster_id'])
    if not share:
        raise IncrementalError("no backup target is assigned to this cluster's folder")
    loc = jobs.location_for_cluster(plan['cluster_id'])
    return share, loc


def image_size(dev: dict) -> int:
    """Virtual size the backed-up image must have, 0 = the clone's own size. Disks: 0, because the
    guest sees its capacity rounded up to whole MiB (a "100 GB" disk is 100,000,595,968 bytes) and
    the clone has that size; capping at the API capacity cut off the end of the disk, the backup
    GPT among it. NVRAM: its real capacity (OVMF refuses a variable store of another size); vTPM:
    its physical size."""
    if dev['type'] in HyperCoreClient.DISK_TYPES:
        return 0
    return int(dev.get('capacity') or 0) or int(dev.get('physical') or 0) or MiB


def guest_size(capacity: int) -> int:
    """The size a guest sees for a disk of this API capacity: rounded up to whole MiB."""
    return -(-int(capacity) // MiB) * MiB


def short_disks(point: dict) -> list[dict]:
    """Disks whose image in this point is smaller than the disk the guest sees (points written
    before image_size stopped capping disks): their last partial MiB, with the backup GPT, is
    missing. [{uuid, image_size, guest_size}]"""
    caps = {b.get('uuid'): int(b.get('capacity') or 0) for b in ((point.get('definition') or {}).get('blockDevs') or [])
            if b.get('type') in HyperCoreClient.DISK_TYPES and b.get('uuid')}
    out = []
    for f in point.get('files') or []:
        cap = caps.get(f.get('uuid'))
        size = int(f.get('size') or 0)
        if cap and size and size < guest_size(cap):
            out.append({'uuid': f['uuid'], 'image_size': size, 'guest_size': guest_size(cap)})
    return out


def device_capacity(dev: dict) -> int:
    """Clone capacity: disks keep their capacity, NVRAM and vTPM get 1 MiB (their real size is below that)."""
    return int(dev['capacity']) if dev['type'] in HyperCoreClient.DISK_TYPES else MiB


def plan_point(chain: dict | None, plan: dict, prev_point: dict | None, full: str | None = None) -> tuple[str, int, int | None, str | None]:
    """(kind, seq, previous_seq, note). A full when there is no chain, no previous point, no anchor,
    a failed synthetic full asked for one, or the full rule of the plan's schedule says so (`full`:
    'real'). Without a full rule (`full` None) the chain takes a full after full_every_n runs; with
    one ('none', 'synthetic') the count does not apply. A synthetic full is a delta plus a new chain
    built afterwards (see synthesize_full)."""
    if chain is None or prev_point is None:
        return 'full', 0, None, None
    if not chain.get('anchor_snapshot_uuid'):
        return 'full', 0, None, 'reference snapshot missing: taking a full instead of an incremental'
    if plan.get('force_full'):
        return 'full', 0, None, ('a real full was asked for: the last synthetic full could not be built, or the chain '
                                 'could not be continued')
    if full == 'real':
        return 'full', 0, None, 'full day of the backup schedule'
    if full is None and int(chain.get('runs_since_full') or 0) >= max(1, int(plan.get('full_every_n') or 14)):
        return 'full', 0, None, f'scheduled full after {chain.get("runs_since_full")} incrementals'
    return 'delta', int(chain['next_seq']), int(prev_point['seq']), None


def chain_out_of_step(e: Exception) -> bool:
    """The proxy refused a point because the chain on the target is not where the catalogue thinks it is: the
    point exists already (the proxy finished one that was never recorded) or its predecessor is missing."""
    text = str(e)
    return ' already exists in ' in text or ('previous point ' in text and ' not in chain' in text)


# ------------------------------------------------------------------ the run
def run_incremental(plan_id: int, policy_id: int | None = None, occurrence=None, full: str | None = None) -> None:
    plan = db.get_schedule(plan_id)
    if plan is None or not plan['enabled'] or not plan.get('cluster_enabled', True):
        log.info('plan %s skipped (missing, disabled or cluster disabled)', plan_id)
        return
    if db.is_run_active(plan_id):
        log.warning('plan %s (%s) still has a run in progress, skipping', plan_id, plan['vm_name'])
        return
    run_id = db.start_run(plan_id, policy_id, occurrence)
    db.update_run(run_id, mode='incremental')
    try:
        hc = jobs.client_for(plan['cluster_id'])
        pf = jobs.wait_until_clear(hc, lambda d: db.update_run(run_id, message=f'waiting for the cluster: {d}'))
        if not pf['ok']:
            db.update_run(run_id, status='SKIPPED', finished_at=_now(),
                          message=f"Deferred: {pf['detail']}. {jobs.DEFERRED_HINT.get(pf['kind'], '')}".strip())
            log.warning('[run %s] deferred: %s', run_id, pf['detail'])
            return
        with vm_lock(plan['cluster_id'], plan['vm_uuid']):
            work_started = _now()
            db.update_run(run_id, work_started_at=work_started)
            _run(plan, run_id, hc, work_started, full)
    except (IncrementalError, HyperCoreError, ProxyError) as e:
        db.update_run(run_id, status='ERROR', message=str(e), finished_at=_now(), progress=None)
        log.error('[run %s] %s', run_id, e)
        discard_empty_chain(run_id)
    except Exception as e:                              # noqa: BLE001 — never kill the scheduler thread
        db.update_run(run_id, status='ERROR', message=f'Unexpected error: {e}', finished_at=_now())
        log.exception('[run %s] unexpected error', run_id)
        discard_empty_chain(run_id)


def backup_progress_text(kind: str, p: dict) -> str:
    """'full: 1200/28141 MiB, device 1/3', and after a disk's copy what the proxy does with it (proxy 0.6.2+)."""
    total_dev = p.get('devices_total', 1)
    text = f'{kind}: {p.get("blocks_done", 0)}/{p["blocks_total"]} MiB, device {min(p.get("devices_done", 0) + 1, total_dev)}/{total_dev}'
    if p.get('phase') == 'check':
        text += ': checking the image'
    elif p.get('phase') == 'checksum':
        text += f': checksum {int(p.get("checksum_done") or 0) >> 20}/{int(p.get("checksum_total") or 0) >> 20} MiB'
    return text


def backup_progress(p: dict) -> dict:
    """The bar of a running backup: green while copying (MiB of all devices), purple while the proxy checks a
    copied disk and reads it back for its checksum (bytes of that disk)."""
    total_dev = p.get('devices_total', 1)
    out = {'phase': p.get('phase') or 'copy', 'device': min(p.get('devices_done', 0) + 1, total_dev), 'devices': total_dev,
           'done': int(p.get('blocks_done') or 0), 'total': int(p.get('blocks_total') or 0)}
    if out['phase'] == 'checksum':
        out['done'] = int(p.get('checksum_done') or 0) >> 20
        out['total'] = int(p.get('checksum_total') or 0) >> 20
    elif out['phase'] == 'check':
        out['done'], out['total'] = 0, 0                 # qemu-img check reports nothing: an indeterminate bar
    return out


def discard_empty_chain(run_id: int) -> bool:
    """A failed run that had started a new chain (a full) leaves partial files on the share and a chain without
    points: remove both, or every failed full eats share space until the share is full (live 2026-11-21: two
    failed fulls of a 28 GB VM filled the lab share). A chain with any point is never touched."""
    try:
        r = db.get_run(run_id)
        chain = db.get_chain(r['chain_id']) if r and r.get('chain_id') else None
        if not chain or chain.get('status') == 'deleted' or db.get_points(chain['id'], include_pruned=True):
            return False
        share = db.get_share(chain['target_id'], with_secret=True) if chain.get('target_id') else None
        if share:
            pc = proxy_client_for(pick_proxy(chain['cluster_id']))
            pc.wait(pc.submit('delete_chain', {'target': {'uri': share['uri_base'], 'username': share.get('username'),
                                                          'password': share.get('password')}, 'chain_dir': chain['chain_dir']}),
                    timeout=3600)
        db.update_chain(chain['id'], status='deleted')
        log.info('[run %s] partial data of the failed full removed from the share (%s)', run_id, chain['chain_dir'])
        return True
    except Exception as e:                              # noqa: BLE001 — the run's own error is what matters
        log.warning('[run %s] partial data of the failed run not removed: %s', run_id, e)
        return False


def _run(plan: dict, run_id: int, hc: HyperCoreClient | None = None, work_started: datetime | None = None,
         full: str | None = None) -> None:
    hc = hc or jobs.client_for(plan['cluster_id'])
    work_started = work_started or _now()
    proxy = pick_proxy(plan['cluster_id'])
    pc = proxy_client_for(proxy)
    db.update_run(run_id, proxy_id=proxy['id'])
    share, loc = _target_for(plan)
    vm = hc.get_vm(plan['vm_uuid'])
    devices = hc.backup_devices(vm)
    if not any(d['type'] in HyperCoreClient.DISK_TYPES for d in devices):
        raise IncrementalError('the VM has no disk to back up')
    definition = hc.definition_of(vm)

    chain = db.get_active_chain(plan['id'])
    prev_point = db.last_point(chain['id']) if chain else None
    # the previous anchor must still exist on the cluster, otherwise this becomes a full
    if chain and chain.get('anchor_snapshot_uuid'):
        anchor_obj = hc.get_snapshot(chain['anchor_snapshot_uuid'])
        if not anchor_obj or anchor_obj.get('state') != 'CREATED':
            db.update_chain(chain['id'], anchor_snapshot_uuid=None)
            chain['anchor_snapshot_uuid'] = None
    kind, seq, prev_seq, note = plan_point(chain, plan, prev_point, full)
    if kind == 'delta' and chain.get('target_id') != share['id']:
        # the folder got another target: the chain's points live on its own target, a delta on the new one has no
        # base. The old chain retires there and expires through retention on that target.
        kind, seq, prev_seq, note = 'full', 0, None, "the folder's backup target changed: taking a full on the new target"
    if kind == 'full' and chain is not None:
        # a new full starts a new chain; the old one retires and expires through retention
        db.update_chain(chain['id'], status='retired')
        old_anchor = chain.get('anchor_snapshot_uuid')
        chain = None
        prev_point = None
    else:
        old_anchor = chain.get('anchor_snapshot_uuid') if chain else None
    if chain is None:
        chain_dir = f"{loc['tenant']}/{manifest_names.chain_dirname(vm['name'], vm['uuid'], time.strftime('%Y%m%d-%H%M%S'))}"
        chain_id = db.add_chain(plan, share['id'], loc['tenant'], chain_dir)
        chain = db.get_chain(chain_id)
    db.update_run(run_id, chain_id=chain['id'], point_kind=kind, message=f'{kind}: creating reference snapshot')
    if note:
        log.warning('[run %s] %s', run_id, note)

    # 1. anchor snapshot (never replicated; a retention deadline so it cannot squat forever)
    label = f"{ANCHOR_PREFIX}-{plan['id']}-{run_id}"
    snap = take_snapshot(hc, vm['uuid'], label, quiesce=True, retain_days=CFG.anchor_retain_days or None)
    snap_uuid = snap['uuid']
    quiesced = snap.get('quiesced')
    serials = hc.snapshot_serials(snap)
    prev_serials = (chain.get('last_serials') or {}) if kind == 'delta' else {}
    resized = resized_devices(devices, (prev_point or {}).get('definition')) if kind == 'delta' else {}
    for u, (old, new) in resized.items():
        msg = f'disk {u[:8]} changed size ({old >> 20} -> {new >> 20} MiB): copied in full inside this point'
        note = f'{note}; {msg}' if note else msg
        log.warning('[run %s] %s', run_id, msg)
    clones: list[str] = []
    lock = proxy_lock(proxy['id'])
    wait_t0 = time.monotonic()
    make_way(proxy['id'], 'a backup')
    lock.acquire()
    lock_wait = time.monotonic() - wait_t0
    # the proxy lock is released exactly once, in the finally, whatever is raised in between (a requests error the
    # proxy client does not wrap, a database error); the new anchor goes when the run did not get through
    unchanged, failed = False, True
    try:
        try:
            # 2. clones + 3. maps
            req_devices = []
            for dev in devices:
                cap = device_capacity(dev)
                clone_uuid = clone_onto(hc, dev['uuid'], snap_uuid, proxy['vm_uuid'], cap, read_only=True)
                clones.append(clone_uuid)
                db.update_chain(chain['id'], active_clones=clones)
                serial = serials.get(dev['uuid'])
                if dev['type'] in HyperCoreClient.DISK_TYPES:
                    if kind == 'delta' and dev['uuid'] in prev_serials and dev['uuid'] not in resized:
                        dev_map = hc.snap_diff(dev['uuid'], prev_serials[dev['uuid']], serial)
                        entry = {'map': dev_map}
                    else:
                        entry = {'map': hc.snap_diff(dev['uuid'], 0, serial)}
                        if kind == 'delta':
                            # new or resized disk inside a delta point: the proxy writes it without a
                            # backing file (`full`); `full_map` is what older proxies read
                            entry['full_map'] = entry['map']
                            entry['full'] = True
                else:
                    entry = {'map': [{'lower': 0, 'upper': 0}]}       # NVRAM / vTPM: 1 MiB, always re-copied
                req_devices.append({'uuid': dev['uuid'], 'type': dev['type'], 'clone_uuid': clone_uuid, 'size': cap,
                                    'image_size': image_size(dev), 'serial': serial, **entry})
            blocks = sum(jobs_blocks(d['map']) for d in req_devices)
            disk_blocks = sum(jobs_blocks(d['map']) for d in req_devices if d['type'] in HyperCoreClient.DISK_TYPES)
            # nothing changed on any disk since the previous point: no proxy job, no new point (see below)
            unchanged = kind == 'delta' and disk_blocks == 0
            if not unchanged:
                db.update_run(run_id, blocks_changed=blocks, message=f'{kind}: {blocks} MiB to copy, proxy {proxy["name"]}')

                # 4. proxy job
                body = {'target': {'uri': share['uri_base'], 'username': share.get('username'), 'password': share.get('password')},
                        'folder': loc['tenant'], 'vm': {'uuid': vm['uuid'], 'name': vm['name']}, 'chain_dir': chain['chain_dir'],
                        'point': {'kind': kind, 'seq': seq, 'previous_seq': prev_seq}, 'devices': req_devices,
                        'definition': definition, 'plan_id': plan['id'], 'run_id': run_id}
                job_id = pc.submit('backup', body)

                def on_progress(p):
                    if p.get('blocks_total'):
                        total_dev = p.get('devices_total', 1)
                        try:                                    # progress text is cosmetic: a db hiccup must not abort the copy
                            db.update_run(run_id, message=backup_progress_text(kind, p), progress=backup_progress(p))
                        except Exception as e:                  # noqa: BLE001
                            log.warning('[run %s] progress update failed: %s', run_id, e)
                try:
                    result = pc.wait(job_id, on_progress, timeout=CFG.task_timeout_hours * 3600)['result']
                except ProxyError as e:
                    if not chain_out_of_step(e):
                        raise
                    # the target holds a point this catalogue never recorded (a restart or a database error after
                    # the proxy finished): this chain cannot be continued, the next run starts a new one
                    db.update_schedule(plan['id'], force_full=True)
                    raise ProxyError(f'{e}; the next run starts a new chain with a full') from e
            # the vulnerability scan reads the same clones before they go (off unless the folder switched it on;
            # never fails the run); clones it could not release yet are its own to clean up
            scan_text, scan_keeps = vulnscan.scan_in_backup(plan, run_id, vm, proxy, pc, devices, clones, unchanged)
            leftover = _delete_clones(hc, [c for c in clones if c not in scan_keeps])
            failed = False
        except Exception:
            try:
                db.update_chain(chain['id'], active_clones=_delete_clones(hc, clones))
            except Exception:                           # noqa: BLE001 — the run's own error is what matters
                log.warning('[run %s] clones of the failed run not recorded for the sweep', run_id, exc_info=True)
            raise
    finally:
        lock.release()
        if failed:
            _safe_delete_snapshot(hc, snap_uuid, 'new anchor')

    if unchanged:
        # no new point, keep the old anchor
        _safe_delete_snapshot(hc, snap_uuid, 'unneeded anchor')
        db.update_chain(chain['id'], active_clones=leftover)
        end = _now()
        db.update_run(run_id, status='COMPLETE', finished_at=end, blocks_changed=0, bytes_written=0,
                      message='No blocks changed since the previous point; nothing written.' + (f' {scan_text}.' if scan_text else ''),
                      **jobs.run_timing(work_started, lock_wait, 0.0, end))
        log.info('[run %s] no changes, skipped', run_id)
        return

    # 5. bookkeeping
    point_id = db.add_point(chain['id'], seq, kind, result['point_dir'], serials, blocks, result.get('bytes_written', 0),
                            result.get('duration_s', 0), result.get('devices', []), definition, run_id, quiesced=quiesced)
    db.update_chain(chain['id'], anchor_snapshot_uuid=snap_uuid, last_serials=serials, next_seq=seq + 1,
                    runs_since_full=0 if kind == 'full' else int(chain.get('runs_since_full') or 0) + 1, active_clones=leftover)
    _safe_delete_snapshot(hc, old_anchor, 'previous anchor')
    if kind == 'full' and plan.get('force_full'):
        db.update_schedule(plan['id'], force_full=False)
    msg = f'{kind} point {result["point_dir"]}: {blocks} MiB changed, {result.get("bytes_written", 0) // MiB} MiB written in {result.get("duration_s", 0):.0f}s'
    if quiesced is False:
        msg += ' (crash-consistent: the guest did not quiesce)'
    if note:
        msg = f'{note}. {msg}'
    if leftover:
        msg += f'; {len(leftover)} clone(s) could not be detached yet (the daily sweep retries)'
    if scan_text:
        msg += f'; {scan_text}'
    synth_s, notice = 0.0, None
    if full == 'synthetic' and kind == 'delta':
        t_syn = time.monotonic()
        syn_msg, notice = synthesize_full(plan, run_id, dict(chain, anchor_snapshot_uuid=snap_uuid), seq, proxy, pc, share, loc,
                                          vm, serials, definition, quiesced)
        synth_s = time.monotonic() - t_syn
        msg = f'{msg}; {syn_msg}'
    retention_msg = apply_retention(plan, pc, share)
    end = _now()
    db.update_run(run_id, status='COMPLETE', finished_at=end, point_id=point_id, bytes_written=result.get('bytes_written', 0),
                  message=f'{msg}. {retention_msg}'.strip(), **({'notice': notice} if notice else {}),
                  **jobs.run_timing(work_started, lock_wait, float(result.get('duration_s') or 0), end, synth_s))
    log.info('[run %s] %s %s', run_id, msg, retention_msg)


def synthesize_full(plan: dict, run_id: int, chain: dict, seq: int, proxy: dict, pc: ProxyClient, share: dict, loc: dict,
                    vm: dict, serials: dict, definition: dict, quiesced) -> tuple[str, str | None]:
    """A synthetic full after tonight's delta: verify the chain up to that point, have the proxy
    build a new chain whose base is that point (no read from the VM), then move the anchor over and
    retire the old chain. When the proxy cannot, or the chain fails its verification, the old chain
    stays as it is and the plan takes a real full on its next run. Returns (message, notice code)."""
    if 'synthesize' not in ((proxy.get('capabilities') or {}).get('jobs') or ['synthesize']):
        db.update_schedule(plan['id'], force_full=True)
        return f'synthetic full not built: proxy {proxy["name"]} is too old for it; the next run takes a real full', 'synthetic_failed'
    db.update_run(run_id, message='synthetic full: verifying the chain')
    try:
        v = verify_chain(chain, share, pc, upto_seq=seq,
                         on_progress=lambda p: _quiet(db.update_run, run_id, message=f'synthetic full: {verify_progress_text(p)}'))
    except ProxyError as e:
        db.update_schedule(plan['id'], force_full=True)
        return f'synthetic full not built: verifying the chain failed ({e}); the next run takes a real full', 'synthetic_failed'
    if not v['ok']:
        db.update_schedule(plan['id'], force_full=True)
        return (f'synthetic full not built: the chain failed its verification ({", ".join(v.get("failed") or []) or "see restore points"}); '
                'the next run takes a real full'), 'synthetic_failed'
    new_dir = f"{loc['tenant']}/{manifest_names.chain_dirname(vm['name'], vm['uuid'], time.strftime('%Y%m%d-%H%M%S'))}"
    target = {'uri': share['uri_base'], 'username': share.get('username'), 'password': share.get('password')}
    db.update_run(run_id, message='synthetic full: building the new base')
    try:
        res = pc.wait(pc.submit('synthesize', {'target': target, 'chain_dir': chain['chain_dir'], 'seq': seq, 'new_chain_dir': new_dir,
                                               'plan_id': plan['id'], 'run_id': run_id}),
                      lambda p: _quiet(db.update_run, run_id, message=f'synthetic full: device {min(p.get("devices_done", 0) + 1, p.get("devices_total") or 1)}/{p.get("devices_total") or 1}'),
                      timeout=CFG.task_timeout_hours * 3600)['result']
    except ProxyError as e:
        try:
            pc.wait(pc.submit('delete_chain', {'target': target, 'chain_dir': new_dir}), timeout=3600)
        except ProxyError:
            log.warning('[run %s] leftover %s on the target after a failed synthetic full', run_id, new_dir)
        db.update_schedule(plan['id'], force_full=True)
        return f'synthetic full not built: {e}; the next run takes a real full', 'synthetic_failed'
    new_id = db.add_chain(plan, share['id'], loc['tenant'], new_dir)
    db.add_point(new_id, 0, 'full', res['point_dir'], serials, 0, res.get('bytes_written', 0), res.get('duration_s', 0),
                 res.get('devices', []), definition, run_id, quiesced=quiesced, synthetic=True)
    # the anchor now belongs to the new chain: the old one must never delete it when it expires
    db.update_chain(new_id, anchor_snapshot_uuid=chain['anchor_snapshot_uuid'], last_serials=serials, next_seq=1, runs_since_full=0)
    db.update_chain(chain['id'], status='retired', anchor_snapshot_uuid=None)
    return f'synthetic full built: new chain, {res.get("bytes_written", 0) // MiB} MiB in {res.get("duration_s", 0):.0f}s', None


def _quiet(fn, *a, **k):
    """Progress text is cosmetic: a db hiccup must not abort a long proxy job."""
    try:
        fn(*a, **k)
    except Exception as e:                      # noqa: BLE001
        log.warning('progress update failed: %s', e)


def jobs_blocks(intervals) -> int:
    return sum(int(i['upper']) - int(i['lower']) + 1 for i in intervals or [])


# ------------------------------------------------------------------ retention
def select_points_to_drop(points: list[dict], retention_points: int | None, retention_days: int | None,
                          now: datetime | None = None) -> list[dict]:
    """Points to prune, oldest first: beyond the count, or older than the age, but never the newest
    point of the newest (active) chain. Points are given oldest first."""
    now = now or _now()
    keep_count = max(1, int(retention_points)) if retention_points else None
    drop = []
    alive = list(points)
    if keep_count is not None and len(alive) > keep_count:
        drop.extend(alive[:len(alive) - keep_count])
        alive = alive[len(alive) - keep_count:]
    if retention_days:
        limit = now.timestamp() - 86400 * int(retention_days)
        for p in alive[:-1]:
            ts = p['created_at'].timestamp() if hasattr(p['created_at'], 'timestamp') else float(p['created_at'])
            if ts < limit:
                drop.append(p)
    return drop


def release_anchor(chain: dict, hc: HyperCoreClient | None = None) -> None:
    """Delete the reference snapshot of a chain whose data is gone (deleted by hand or by
    retention); nothing can be delta'd against it any more."""
    snap = chain.get('anchor_snapshot_uuid')
    if not snap:
        return
    try:
        hc = hc or jobs.client_for(chain['cluster_id'])
        _safe_delete_snapshot(hc, snap, 'anchor of deleted chain')
    except (HyperCoreError, IncrementalError) as e:
        log.warning('anchor snapshot %s of chain %s not deleted: %s', snap[:8], chain['id'], e)
    db.update_chain(chain['id'], anchor_snapshot_uuid=None)


def apply_retention(plan: dict, pc: ProxyClient, share: dict) -> str:
    points = db.points_for_plan_retention(plan['id'])
    drop = select_points_to_drop(points, plan.get('retention'), plan.get('retention_days'))
    if not drop:
        return f'Retention: {len(points)} point(s) kept.'
    by_chain: dict[int, list[dict]] = {}
    for p in drop:
        by_chain.setdefault(p['chain_id'], []).append(p)
    pruned, skipped = 0, 0
    for chain_id, pts in by_chain.items():
        chain = db.get_chain(chain_id)
        # every chain is pruned on its own target: after a target change the old chains are still on the old one
        # (deleting them on the new target "succeeds" on a missing directory and the data would stay for ever)
        cshare = share if chain.get('target_id') == share['id'] else (
            db.get_share(chain['target_id'], with_secret=True) if chain.get('target_id') else None)
        if not cshare:
            log.warning('retention: chain %s has no target any more; its points are left alone', chain_id)
            skipped += len(pts)
            continue
        remaining = [p for p in db.get_points(chain_id) if p['id'] not in {x['id'] for x in pts}]
        body = {'target': {'uri': cshare['uri_base'], 'username': cshare.get('username'), 'password': cshare.get('password')},
                'chain_dir': chain['chain_dir']}
        try:
            if not remaining:
                pc.wait(pc.submit('delete_chain', body), timeout=3600)
                for p in pts:
                    db.update_point(p['id'], status='pruned')
                db.update_chain(chain_id, status='deleted')
                release_anchor(chain)
            else:
                res = pc.wait(pc.submit('prune', dict(body, keep_min_seq=remaining[0]['seq'])), timeout=6 * 3600)['result']
                for p in pts:
                    db.update_point(p['id'], status='pruned')
                # the surviving oldest point now lives in the base directory
                for seq, d in (res.get('dirs') or {}).items():
                    row = next((r for r in remaining if r['seq'] == int(seq)), None)
                    if row and row['dir'] != d:
                        db._exec('UPDATE backup.points SET dir = %s WHERE id = %s', (d, row['id']))
            pruned += len(pts)
        except ProxyError as e:
            return f'Retention: pruning failed on chain {chain_id}: {e}'
    return (f'Retention: pruned {pruned} point(s), {len(points) - pruned} kept'
            + (f' ({skipped} due on a chain whose target no longer exists)' if skipped else '') + '.')


# ------------------------------------------------------------------ sweeps
def sweep_cluster(cluster_id: str, max_age_days: int = 30) -> dict:
    """Remove our stale anchor snapshots (not referenced by any chain, older than max_age_days),
    clones left on proxies by interrupted runs, and cloud-init ISOs still attached to proxy VMs.
    Called daily and on service start."""
    out = {'snapshots': 0, 'clones': 0, 'cloud_init': 0}
    try:
        hc = jobs.client_for(cluster_id)
    except HyperCoreError as e:
        log.warning('sweep: %s', e)
        return out
    referenced = {c['anchor_snapshot_uuid'] for c in db.get_chains(cluster_id, include_deleted=True) if c.get('anchor_snapshot_uuid')}
    cutoff = time.time() - 86400 * max_age_days
    for s in hc.list_snapshots():
        if (s.get('label') or '').startswith(ANCHOR_PREFIX + '-') and s['uuid'] not in referenced and (s.get('timestamp') or 0) < cutoff:
            _safe_delete_snapshot(hc, s['uuid'], 'stale anchor')
            out['snapshots'] += 1
    for ch in db.chains_with_clones():
        if ch['cluster_id'] != cluster_id:
            continue
        if db.plan_run_active(ch.get('plan_id')):
            # a run that is going on holds these clones (the sweep after a restart once deleted them mid-copy)
            continue
        _delete_clones(hc, list(ch.get('active_clones') or []))
        db.update_chain(ch['id'], active_clones=[])
        out['clones'] += len(ch.get('active_clones') or [])
    try:
        out.update(sweep_targets(cluster_id))
    except Exception:                                   # noqa: BLE001 — e.g. no proxy reachable: tomorrow again
        log.warning('sweep of targets for cluster %s failed', cluster_id, exc_info=True)
    for p in db.get_proxies(cluster_id):
        if not p.get('vm_uuid'):
            continue
        try:
            if remove_cloud_init_disk(hc, p['vm_uuid']):
                out['cloud_init'] += 1
                log.warning('cloud-init ISO removed from proxy VM %s (%s): it carried the proxy token', p.get('name'), p['vm_uuid'][:8])
        except (HyperCoreError, IncrementalError) as e:
            log.warning('cloud-init disk of proxy %s: %s', p.get('name'), e)
    return out


def sweep_targets(cluster_id: str, now: datetime | None = None) -> dict:
    """On the targets, through one of the cluster's proxies: chains without any point older than a day (a failed
    full whose partial data discard_empty_chain could not remove), each on its own target, and restore
    directories (<tenant>/_restore/*) older than a day that a failed restore left behind."""
    out = {'empty_chains': 0, 'restore_dirs': 0}
    from datetime import timedelta
    cutoff = (now or _now()) - timedelta(days=1)
    empty = db.empty_chains(cluster_id, cutoff)
    folders = db.chain_folders(cluster_id)
    if not empty and not folders:
        return out
    pc = proxy_client_for(pick_proxy(cluster_id))
    shares: dict = {}

    def target(tid):
        if tid not in shares:
            s = db.get_share(tid, with_secret=True) if tid else None
            shares[tid] = {'uri': s['uri_base'], 'username': s.get('username'), 'password': s.get('password')} if s else None
        return shares[tid]
    for ch in empty:
        t = target(ch.get('target_id'))
        try:
            if t:
                pc.wait(pc.submit('delete_chain', {'target': t, 'chain_dir': ch['chain_dir']}), timeout=3600)
            db.update_chain(ch['id'], status='deleted')
            release_anchor(ch)
            out['empty_chains'] += 1
            log.info('sweep: chain %s without points removed (%s)', ch['id'], ch['chain_dir'])
        except ProxyError as e:
            log.warning('sweep: chain %s without points not removed: %s', ch['id'], e)
    for f in folders:
        t = target(f['target_id'])
        if not t or jobs.is_nfs(t['uri']):          # restores (and so restore directories) are SMB only
            continue
        try:
            res = pc.wait(pc.submit('sweep', {'target': t, 'folder': f['folder_slug'], 'older_than_hours': 24}), timeout=600)
            out['restore_dirs'] += len((res.get('result') or {}).get('removed') or [])
        except ProxyError as e:
            log.warning('sweep: restore directories in %s not removed: %s', f['folder_slug'], e)
    return out


def remove_cloud_init_disk(hc: HyperCoreClient, vm_uuid: str) -> str | None:
    """HyperCore keeps the cloud-init document of a deployed proxy VM as a NoCloud ISO attached
    to the VM, on a Scribe volume anyone with access to the VM can clone or mount; the document
    carries the proxy's API token. Once the proxy is registered the ISO has done its job: delete
    the device, or, while the VM runs and refuses that ('Still in use'), eject the ISO so the
    volume is unreferenced. Returns 'deleted', 'ejected' or None (nothing attached)."""
    vm = hc.get_vm(vm_uuid)
    if not vm:
        return None
    outcome = None
    for b in vm.get('blockDevs', []):
        if b.get('type') != 'IDE_CDROM' or not (b.get('name') or '').startswith('cloud-init-') or not b.get('path'):
            continue
        try:
            wait_task(hc, hc.delete_block_device(b['uuid']), 'remove cloud-init disk', 120)
            outcome = 'deleted'
        except (HyperCoreError, IncrementalError) as e:
            log.info('cloud-init disk of %s not deletable while running (%s); ejecting', vm_uuid[:8], e)
            wait_task(hc, hc.patch_block_device(b['uuid'], path=''), 'eject cloud-init disk', 120)
            outcome = 'ejected'
    return outcome


# ------------------------------------------------------------------ verification
def record_verify_result(chain_id: int, res: dict) -> tuple[bool, dict]:
    """Apply a proxy verify result to the chain's points: a checked point that passed gets
    verified_at and loses any earlier error, a failing one gets the mismatch text in
    verify_error. Both record the attempt (verify_checked_at). A point that newly fails opens an alert
    (the dashboard mails the closest admin and shows it on the cluster card); a pass closes it.
    Returns (ok, {point dir: error text})."""
    results = res.get('points') or {}
    now = _now()
    failed: dict[str, str] = {}
    chain = None
    for pt in db.get_points(chain_id):
        r = results.get(pt['dir'])
        if r is None:
            continue
        if r.get('ok'):
            had_error = pt.get('verify_error')
            db.update_point(pt['id'], verified_at=now, verify_error=None, verify_checked_at=now)
            if had_error:
                _safe_alert('resolve_verify_alerts', point_id=pt['id'], kind='failed')
        else:
            text = '; '.join(r.get('mismatches') or ['checksum differs'])[:500]
            db.update_point(pt['id'], verify_error=text, verify_checked_at=now)
            failed[pt['dir']] = text
            chain = chain or db.get_chain(chain_id)
            if chain:
                _safe_alert('raise_verify_alert', 'failed', chain, pt, text)
    return bool(res.get('ok')) and not failed, failed


def _safe_alert(name: str, *a, **kw):
    """Alerts never break the verification that raised them (e.g. a database still before migration 052)."""
    try:
        return getattr(db, name)(*a, **kw)
    except Exception:                                   # noqa: BLE001
        log.warning('verify alert bookkeeping failed', exc_info=True)
        return None


def verify_chain(chain: dict, share: dict, pc: ProxyClient, upto_seq: int | None = None, on_progress=None,
                 timeout: float = 6 * 3600) -> dict:
    """Re-hash a chain (or its points up to `upto_seq`, the backing chain of a restore point) on
    the proxy and record the outcome per point. Returns the proxy result plus `failed`."""
    body = {'target': {'uri': share['uri_base'], 'username': share.get('username'), 'password': share.get('password')},
            'chain_dir': chain['chain_dir']}
    if upto_seq is not None:
        body['upto_seq'] = int(upto_seq)
    res = pc.wait(pc.submit('verify', body), on_progress=on_progress, timeout=timeout)['result'] or {}
    if res.get('healed'):
        # a prune by a proxy before 0.6.3 left stale checksums in these points; 0.6.5 re-took them once
        log.info('chain %s: checksums re-taken after a prune by an older proxy: %s', chain['id'], ', '.join(res['healed']))
    ok, failed = record_verify_result(chain['id'], res)
    res['ok'] = ok
    res['failed'] = failed
    return res


def verify_progress_text(p: dict) -> str:
    """One line for a run/restore message from the proxy's verify progress."""
    total = p.get('points_total') or 0
    if not total:
        return 'verifying chain'
    cur = min((p.get('points_done') or 0) + 1, total)
    return f"verifying chain: point {cur}/{total}, {(p.get('bytes_done') or 0) >> 20}/{(p.get('bytes_total') or 0) >> 20} MiB"


_VERIFY_RUNS: dict[int, dict] = {}        # chain id -> {state, progress, result, error, started_at}


def verify_status(chain_id: int) -> dict | None:
    return _VERIFY_RUNS.get(chain_id)


def start_verify(chain_id: int) -> dict:
    """Begin a background verify of a chain (the manual Verify button; a whole chain takes longer
    than one HTTP request). verify_status() follows it. Refuses while one is running."""
    cur = _VERIFY_RUNS.get(chain_id)
    if cur and cur['state'] == 'running':
        return cur
    ch = db.get_chain(chain_id)
    if not ch:
        raise IncrementalError('chain not found')
    share = db.get_share(ch['target_id'], with_secret=True) if ch.get('target_id') else None
    if not share:
        raise IncrementalError('the chain has no target any more')
    proxy = pick_proxy(ch['cluster_id'])
    pc = proxy_client_for(proxy)
    entry = {'state': 'running', 'progress': {}, 'result': None, 'error': None, 'started_at': _now().isoformat()}
    _VERIFY_RUNS[chain_id] = entry

    def run():
        try:
            entry['result'] = verify_chain(ch, share, pc, on_progress=lambda p: entry.__setitem__('progress', dict(p)))
            entry['state'] = 'done'
        except (ProxyError, IncrementalError) as e:
            entry['error'] = str(e)
            entry['state'] = 'failed'
        except Exception as e:                                     # noqa: BLE001
            log.exception('verify of chain %s failed', chain_id)
            entry['error'] = f'unexpected error: {e}'
            entry['state'] = 'failed'

    threading.Thread(target=run, name=f'verify-{chain_id}', daemon=True).start()
    return entry
