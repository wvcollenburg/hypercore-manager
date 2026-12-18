"""
api.py — REST API of the Backup service (port 8082), consumed by the dashboard proxy.

Bearer token (BACKUP_API_TOKEN); empty token = no auth (dev). Every list call takes
?cluster=<uuid>; mutations name the cluster in the body or via the schedule.
"""
from __future__ import annotations

import logging
import os
import re
import threading
from datetime import date, datetime, timedelta, timezone
from functools import wraps

from flask import Flask, jsonify, request

import cluster_registry
import config as cfg_module
import db
import jobs
import flr
import incremental
import policies
import proxy_image
import recurrence
import scheduler
import verifier
import vmedit
import vulnmatch
import mitigations
import vulnscan
from hypercore import HyperCoreError, LengthStream
from proxy_client import ProxyError, certificate_fingerprint, normalise_fingerprint

log = logging.getLogger('backup.api')
app = Flask('backup.api')


def _require_token(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        token = app.config.get('API_TOKEN', '')
        if token:
            auth = request.headers.get('Authorization', '')
            if not auth.startswith('Bearer ') or auth[7:] != token:
                return jsonify({'error': 'Unauthorized'}), 401
        return f(*args, **kwargs)
    return decorated


def _ser(row):
    if row is None:
        return None
    out = {}
    for k, v in dict(row).items():
        if k == 'smb_pass_enc':
            out['has_smb_password'] = bool(v)
            continue
        out[k] = v.isoformat() if isinstance(v, (datetime, date)) else v
    return out


def _plain(v):
    """Nested rows as JSON: datetimes and dates as ISO text."""
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    return v


def _cluster_arg():
    cid = (request.args.get('cluster') or '').strip()
    return cid if cluster_registry.is_uuid(cid) else None


def _clusters_arg():
    """The clusters a list covers: ?clusters=a,b (the dashboard sends the folder's clusters the user may
    see), else the one ?cluster, else None (all)."""
    raw = (request.args.get('clusters') or '').strip()
    if raw:
        ids = [c for c in (x.strip() for x in raw.split(',')) if cluster_registry.is_uuid(c)]
        return ids or ['00000000-0000-0000-0000-000000000000']     # asked for none valid: match nothing
    return _cluster_arg()


def _err(msg, code=400):
    return jsonify({'error': msg}), code


@app.get('/health')
def health():
    return jsonify({'status': 'ok', 'service': 'backup'}), 200


@app.get('/api/v1/status')
@_require_token
def status():
    cfg = cfg_module.load()
    cid = _cluster_arg()
    loc = jobs.location_for_cluster(cid) if cid else None
    pf = None
    if cid:
        # never wait for the cluster here: the last answer, refreshed in the background when stale
        pf = jobs.preflight_cached(cid, max_age=60)
        if pf and not pf['ok']:
            pf = dict(pf, hint=jobs.DEFERRED_HINT.get(pf['kind'], ''))
    return jsonify({
        'service': 'backup',
        # update in progress / node missing: the dashboard shows a banner, runs are deferred
        'preflight': pf,
        'default_retention': cfg.default_retention,
        'default_run_time': cfg.default_run_time,
        # plan run times are read in the cluster's zone (HyperCore's /TimeZone, or the stack's TZ)
        'cluster_timezone': (lambda c: c.effective_timezone if c else None)(cluster_registry.get(cid)) if cid else None,
        'task_timeout_hours': cfg.task_timeout_hours,
        'plans': len(db.get_schedules(cid)),
        'proxies': len([p for p in db.get_proxies(cid, enabled_only=True) if p.get('vm_uuid')]) if cid else 0,
        'default_mode': 'incremental' if cid and any(p.get('vm_uuid') for p in db.get_proxies(cid, enabled_only=True)) else 'export',
        # where this cluster's exports go: the share assigned to its folder, or null
        'location': {'share_name': loc['share_name'], 'base': loc['base'], 'tenant': loc['tenant']} if loc else None,
    })


# ------------------------------------------------------------------ owners
def owner_of(kind: str, ident: str) -> dict | None:
    """{cluster_id, vm_uuid, folder_id} of a resource addressed by its own id, for the dashboard's
    access check (it cannot tell which cluster and VM a plan, chain, point or mount belongs to).
    None when it does not exist. vm_uuid is None for cluster-level resources (proxies)."""
    def chain_owner(chain):
        return {'cluster_id': str(chain['cluster_id']), 'vm_uuid': chain.get('vm_uuid')} if chain else None
    try:
        if kind == 'mount':
            m = flr._MOUNTS.get(ident)
            return chain_owner(db.get_chain(m['chain_id'])) if m else None
        num = int(ident)
    except (TypeError, ValueError):
        return None
    if kind == 'plan':
        p = db.get_schedule(num)
        return {'cluster_id': str(p['cluster_id']), 'vm_uuid': p['vm_uuid']} if p else None
    if kind == 'chain':
        return chain_owner(db.get_chain(num))
    if kind == 'point':
        pt = db.get_point(num)
        return chain_owner(db.get_chain(pt['chain_id'])) if pt else None
    if kind == 'restore':
        r = db.get_restore(num)
        if not r:
            return None
        ch = db.get_chain(r['chain_id']) if r.get('chain_id') else None
        return {'cluster_id': r['cluster_id'], 'vm_uuid': (ch or {}).get('vm_uuid')}
    if kind == 'proxy':
        p = db.get_proxy(num)
        return {'cluster_id': str(p['cluster_id']), 'vm_uuid': None} if p else None
    if kind == 'test_run':
        t = db.get_test_run(num)
        return {'cluster_id': t['cluster_id'], 'vm_uuid': t['vm_uuid']} if t else None
    if kind == 'change':
        c = vmedit.get(num)
        return {'cluster_id': str(c['cluster_id']), 'vm_uuid': c.get('vm_uuid') or None, 'kind': c.get('kind')} if c else None
    if kind == 'vuln_decision':
        d = db.get_decision(num)
        return {'cluster_id': d['cluster_id'], 'vm_uuid': d['vm_uuid'] if d['scope'] == 'vm' else None, 'kind': d['kind'],
                'scope': d['scope'], 'folder_id': d['folder_id'], 'tag': d.get('tag'), 'created_by': d['created_by'],
                'author_rank': d['author_rank'], 'author_node': str(d['author_node']) if d['author_node'] else None,
                'active': d['ended_at'] is None} if d else None
    if kind == 'vuln_note':
        n = db.get_note(num)
        return {'cluster_id': n['cluster_id'], 'vm_uuid': n['vm_uuid'], 'author': n['author']} if n else None
    if kind == 'policy':
        p = db.get_policy(num)
        return {'cluster_id': None, 'vm_uuid': None, 'folder_id': p['folder_id']} if p else None
    return None


@app.get('/api/v1/owner')
@_require_token
def owner():
    o = owner_of(request.args.get('kind') or '', request.args.get('id') or '')
    if o is None:
        return _err('not found', 404)
    if o.get('folder_id') is not None:
        o['folder_id'] = str(o['folder_id'])
    return jsonify(o)


# ------------------------------------------------------------------ VM edits
# Edits and power actions for one VM, now or at run_at (see vmedit.py). The dashboard lets only
# admins through and names the user in created_by / cancelled_by.
def _vmedit_row(r):
    return _plain({k: v for k, v in r.items()})


@app.get('/api/v1/vmedit/vm')
@_require_token
def vmedit_vm():
    """Everything the edit window needs: the VM, the cluster's nodes, ISOs, snapshot schedules and
    this VM's replications, plus its change sets."""
    cid, vm_uuid = _cluster_arg(), (request.args.get('vm') or '').strip()
    if not cid or not vm_uuid:
        return _err('cluster and vm required')
    try:
        hc = jobs.client_for(cid)
        vm = hc.get_vm(vm_uuid)
        nodes = hc.list_nodes()
        isos = hc.list_isos()
        schedules = hc._request('GET', '/VirDomainSnapshotSchedule') or []
        reps = [r for r in (hc._request('GET', '/VirDomainReplication') or []) if r.get('sourceDomainUUID') == vm_uuid]
        # the target cluster's name comes from the replication's connection (a replication's own label is usually empty)
        conn_list = hc._request('GET', '/RemoteClusterConnection') or []
        conns = {c.get('uuid'): c for c in conn_list}
        snaps = hc.list_snapshots(vm_uuid)
    except HyperCoreError as e:
        return _err(str(e), 502)
    vm.pop('cloudInitData', None)                    # often holds passwords or keys
    return jsonify({
        'vm': vm,
        'nodes': [{'uuid': n.get('uuid'), 'lan_ip': n.get('lanIP'), 'peer_id': n.get('peerID')} for n in nodes],
        'isos': [{'uuid': i.get('uuid'), 'name': i.get('name'), 'size': i.get('size'), 'ready': i.get('readyForInsert')}
                 for i in isos],
        'schedules': [{'uuid': x.get('uuid'), 'name': x.get('name')} for x in schedules],
        'replications': [{'uuid': r.get('uuid'), 'label': r.get('label'), 'enable': r.get('enable'),
                          'target': r.get('targetDomainUUID'),
                          'connection': r.get('connectionUUID'),
                          'target_cluster': ((conns.get(r.get('connectionUUID')) or {}).get('remoteClusterInfo') or {}).get('clusterName') or '',
                          'connection_status': (conns.get(r.get('connectionUUID')) or {}).get('connectionStatus') or ''}
                         for r in reps],
        'connections': [{'uuid': c.get('uuid'), 'cluster': (c.get('remoteClusterInfo') or {}).get('clusterName') or c.get('uuid'),
                         'status': c.get('connectionStatus') or ''} for c in conn_list],
        'changes': [_vmedit_row(r) for r in vmedit.list_changes(cid, vm_uuid, 20)],
        'snapshots': sorted([{'uuid': x.get('uuid'), 'label': x.get('label'), 'timestamp': x.get('timestamp'), 'type': x.get('type'),
                              'retain_until': x.get('localRetainUntilTimestamp')} for x in snaps], key=lambda x: -(x['timestamp'] or 0)),
    })


def _new_vm_options(hc):
    return {'nodes': [{'uuid': n.get('uuid'), 'lan_ip': n.get('lanIP'), 'peer_id': n.get('peerID')} for n in hc.list_nodes()],
            'isos': [{'uuid': i.get('uuid'), 'name': i.get('name'), 'size': i.get('size')} for i in hc.list_isos() if i.get('readyForInsert') is not False],
            'images': [{'uuid': d.get('uuid'), 'name': d.get('name'), 'capacity': d.get('capacityBytes') or d.get('capacity')}
                       for d in (hc._request('GET', '/VirtualDisk') or [])],
            'schedules': [{'uuid': x.get('uuid'), 'name': x.get('name')} for x in (hc._request('GET', '/VirDomainSnapshotSchedule') or [])]}


@app.get('/api/v1/vmedit/options')
@_require_token
def vmedit_options():
    """What the New VM form offers: ISOs, images (VirtualDisk), snapshot schedules, nodes."""
    cid = _cluster_arg()
    if not cid:
        return _err('cluster required')
    try:
        return jsonify(_new_vm_options(jobs.client_for(cid)))
    except HyperCoreError as e:
        return _err(str(e), 502)


@app.post('/api/v1/vmedit/new')
@_require_token
def vmedit_new():
    """{cluster_id, spec, run_at, created_by}: a new VM, now or at run_at."""
    b = request.get_json(silent=True) or {}
    cid = str(b.get('cluster_id') or '')
    if not cluster_registry.is_uuid(cid):
        return _err('cluster_id required')
    run_at = None
    if b.get('run_at'):
        try:
            run_at = datetime.fromisoformat(str(b['run_at']).replace('Z', '+00:00'))
        except ValueError:
            return _err('run_at must be an ISO date and time')
        if run_at.tzinfo is None or run_at < datetime.now(timezone.utc):
            return _err('run_at must be a future time with a time zone')
    try:
        opts = _new_vm_options(jobs.client_for(cid))
        p = vmedit.plan_create(b.get('spec') or {}, opts['isos'], opts['images'], opts['schedules'])
        change_id = vmedit.create(cid, {'uuid': '', 'name': p['name']}, 'create', p, run_at, False, 10, b.get('created_by'))
    except HyperCoreError as e:
        return _err(str(e), 502)
    except vmedit.EditError as e:
        return _err(str(e), 409)
    if run_at is None:
        scheduler.enqueue_vm_change(change_id)
    return jsonify({'id': change_id, 'summary': p['summary']})


@app.get('/api/v1/vmedit/changes')
@_require_token
def vmedit_changes():
    cid = _cluster_arg()
    if not cid:
        return _err('cluster required')
    try:
        limit = int(request.args.get('limit') or 50)
    except ValueError:
        return _err('limit must be a whole number')
    return jsonify({'changes': [_vmedit_row(r) for r in vmedit.list_changes(cid, request.args.get('vm') or None,
                                                                           max(1, min(limit, 500)))]})


@app.post('/api/v1/vmedit/changes')
@_require_token
def vmedit_create():
    """{cluster_id, vm_uuid, kind: edit|power|delete, ops, run_at: ISO|null, force_off,
    shutdown_timeout_min, confirm_name, created_by}"""
    b = request.get_json(silent=True) or {}
    cid, vm_uuid = str(b.get('cluster_id') or ''), str(b.get('vm_uuid') or '')
    if not cluster_registry.is_uuid(cid) or not vm_uuid:
        return _err('cluster_id and vm_uuid required')
    run_at = None
    if b.get('run_at'):
        try:
            run_at = datetime.fromisoformat(str(b['run_at']).replace('Z', '+00:00'))
        except ValueError:
            return _err('run_at must be an ISO date and time')
        if run_at.tzinfo is None:
            return _err('run_at needs a time zone')
        if run_at < datetime.now(timezone.utc):
            return _err('run_at is in the past')
    try:
        timeout = int(b.get('shutdown_timeout_min') or 10)
        if not 1 <= timeout <= 120:
            raise ValueError
    except (TypeError, ValueError):
        return _err('shutdown_timeout_min must be between 1 and 120')
    try:
        hc = jobs.client_for(cid)
        vm = hc.get_vm(vm_uuid)
        ctx = {}
        if any((o or {}).get('op') == 'replication' for o in b.get('ops') or []):
            ctx = {'replications': [r for r in (hc._request('GET', '/VirDomainReplication') or []) if r.get('sourceDomainUUID') == vm_uuid],
                   'connections': hc._request('GET', '/RemoteClusterConnection') or []}
    except HyperCoreError as e:
        return _err(str(e), 502)
    try:
        p = vmedit.plan(str(b.get('kind') or 'edit'), b.get('ops') or [], vm, ctx)
        if not vmedit.confirm_ok(p['destructive'], b.get('confirm_name'), vm):
            return _err('type the VM\'s name to confirm', 409)
        change_id = vmedit.create(cid, vm, str(b.get('kind') or 'edit'), p, run_at, bool(b.get('force_off')),
                                  timeout, b.get('created_by'))
    except vmedit.EditError as e:
        return _err(str(e), 409)
    if run_at is None:
        scheduler.enqueue_vm_change(change_id)
    return jsonify({'id': change_id, 'cycle': p['cycle'], 'summary': p['summary']})


@app.post('/api/v1/vmedit/changes/<int:change_id>/cancel')
@_require_token
def vmedit_cancel(change_id):
    b = request.get_json(silent=True) or {}
    cid = str(b.get('cluster_id') or _cluster_arg() or '')
    if not vmedit.cancel(change_id, cid, b.get('created_by')):
        return _err('only a scheduled change that has not started can be cancelled', 409)
    return jsonify({'ok': True})


# ---------------------------------------------------------------------- media
# ISOs and uploaded disk images (VirtualDisk) on a cluster. The dashboard decides who sees and manages which
# (dashboard/media.py, config.media); this service only talks to HyperCore.
_MEDIA_KINDS = ('iso', 'disk')
_CONVERTING = __import__('re').compile(r'^uploading-')
_CONVERT_WAIT_SECONDS = 15 * 60          # how long an upload waits for HyperCore's conversion before it answers 202


def _media_list(hc) -> dict:
    """The cluster's ISOs (with the VMs whose CD-ROM holds each) and disk images."""
    isos = hc.list_isos()
    disks = hc._request('GET', '/VirtualDisk') or []
    used: dict[str, list[str]] = {}
    for vm in hc._request('GET', '/VirDomain') or []:
        for d in vm.get('blockDevs') or []:
            if d.get('type') == 'IDE_CDROM' and d.get('path'):
                used.setdefault(str(d['path']), []).append(vm.get('name') or vm.get('uuid'))
    return {
        'isos': [{'uuid': i.get('uuid'), 'name': i.get('name'), 'size': i.get('size'), 'ready': i.get('readyForInsert'),
                  'in_use': sorted(used.get(str(i.get('path') or ''), []))} for i in isos],
        # a qcow2 / vmdk / vhd(x) upload is converted to HyperCore's own format first: until then it is listed as
        # 'uploading-<name>' (and gets a new uuid when it is done)
        'disks': [{'uuid': d.get('uuid'), 'name': _CONVERTING.sub('', d.get('name') or ''),
                   'converting': bool(_CONVERTING.match(d.get('name') or '')),
                   'size': d.get('capacityBytes') or d.get('capacity')} for d in disks],
    }


@app.get('/api/v1/media')
@_require_token
def media_list():
    cid = _cluster_arg()
    if not cid:
        return _err('cluster required')
    try:
        return jsonify(_media_list(jobs.client_for(cid)))
    except HyperCoreError as e:
        return _err(str(e), 502)


UPLOAD_STALL_SECONDS = 300               # no data for this long: the sender is gone, the upload is void


class UploadInterrupted(Exception):
    """The body of an upload did not arrive completely (the sender stopped, the connection broke, nothing came
    for UPLOAD_STALL_SECONDS)."""


def _body_chunks(size: int, got: dict, chunk: int = 1 << 20):
    """The request body as it arrives, exactly `size` bytes; got['n'] counts what came. A body that ends early,
    breaks, or stalls raises UploadInterrupted."""
    sock = request.environ.get('werkzeug.socket')
    if sock is not None:
        try:
            sock.settimeout(UPLOAD_STALL_SECONDS)       # a sender that vanished without closing: void, not forever
        except OSError:
            pass
    left = size
    while left > 0:
        try:
            data = request.stream.read(min(chunk, left))
        except Exception as e:                           # noqa: BLE001 — disconnect, timeout, reset
            raise UploadInterrupted(f'the upload broke off after {size - left} of {size} bytes: {e}') from e
        if not data:
            raise UploadInterrupted(f'the upload ended after {size - left} of {size} bytes')
        left -= len(data)
        got['n'] = size - left
        yield data


# uploads this process is running (the ids of backup.media_uploads); a row not in here is an orphan of an earlier run
_ACTIVE_UPLOADS: set[int] = set()


def start_upload_sweep(wait=None) -> threading.Thread:
    """At start, in the background: void the uploads an earlier run left unfinished, retrying while the database is
    not up yet (a host reboot starts everything at once)."""
    wait = wait or threading.Event().wait

    def run():
        for _ in range(30):
            wait(20)
            if sweep_media_uploads() is not None:
                return
    t = threading.Thread(target=run, name='upload-sweep', daemon=True)
    t.start()
    return t


def _upload_begin(cid: str, kind: str, name: str, size: int) -> int | None:
    try:
        row = db._one('INSERT INTO backup.media_uploads (cluster_id, kind, name, size) VALUES (%s, %s, %s, %s) RETURNING id',
                      (cid, kind, name, size))
    except Exception:                                    # noqa: BLE001 — before migration 060: the inline cleanup still works
        return None
    _ACTIVE_UPLOADS.add(row['id'])
    return row['id']


def _upload_uuid(uid: int | None, hc_uuid: str) -> None:
    if uid is not None:
        db._exec('UPDATE backup.media_uploads SET hc_uuid = %s WHERE id = %s', (hc_uuid, uid))


def _upload_end(uid: int | None) -> None:
    if uid is not None:
        _ACTIVE_UPLOADS.discard(uid)
        try:
            db._exec('DELETE FROM backup.media_uploads WHERE id = %s', (uid,))
        except Exception:                                # noqa: BLE001 — the sweep at start removes it
            pass


def _void_upload(hc, kind: str, name: str, hc_uuid: str | None) -> bool:
    """Delete what an incomplete upload left on the cluster: the ISO it created (never one that is ready for insert:
    that one did arrive), or the disk image HyperCore lists as 'uploading-<name>'. True when nothing is left."""
    if kind == 'iso':
        if not hc_uuid:
            return True
        iso = next((i for i in hc.list_isos() if i.get('uuid') == hc_uuid), None)
        if iso is None or iso.get('readyForInsert'):
            return True
        tag = hc.delete_iso(hc_uuid)
        if tag:
            incremental.wait_task(hc, tag, 'void ISO', 600)
        return True
    left = [d for d in (hc._request('GET', '/VirtualDisk') or []) if d.get('name') == f'uploading-{name}']
    for d in left:
        tag = (hc._request('DELETE', f"/VirtualDisk/{d['uuid']}") or {}).get('taskTag', '')
        if tag:
            incremental.wait_task(hc, tag, 'void disk image', 600)
    return True


def sweep_media_uploads() -> int | None:
    """Uploads an earlier run of this service left unfinished (it stopped mid-upload): void what they left on the
    cluster. Called at start; returns how many were cleaned up, None when the database could not be read."""
    try:
        rows = db._all('SELECT id, cluster_id::text AS cluster_id, kind, name, hc_uuid FROM backup.media_uploads')
    except Exception:                                    # noqa: BLE001 — database not up yet, or before migration 060
        return None
    done = 0
    for r in rows:
        if r['id'] in _ACTIVE_UPLOADS:
            continue
        try:
            if _void_upload(jobs.client_for(r['cluster_id']), r['kind'], r['name'], r['hc_uuid']):
                log.warning('upload of %s %s to cluster %s did not finish (the service stopped): removed from the cluster',
                            r['kind'], r['name'], r['cluster_id'])
                db._exec('DELETE FROM backup.media_uploads WHERE id = %s', (r['id'],))
                done += 1
        except Exception as e:                           # noqa: BLE001 — cluster unreachable: next start tries again
            log.warning('could not clean up the unfinished upload %s: %s', r['name'], e)
    return done


@app.put('/api/v1/media/upload')
@_require_token
def media_upload():
    """?cluster=&kind=iso|disk&name=  body: the file, with its Content-Length. Streams it into the cluster:
    an ISO is created, filled and made ready for insert; a disk image becomes a VirtualDisk. The dashboard
    has checked the name and the uploader's right; a name already on the cluster is refused here."""
    cid, kind, name = _cluster_arg(), request.args.get('kind'), (request.args.get('name') or '').strip()
    if not cid or kind not in _MEDIA_KINDS or not name:
        return _err('cluster, kind (iso or disk) and name are required')
    size = request.content_length or 0
    if size <= 0:
        return _err('the upload needs a Content-Length')
    import time
    try:
        hc = jobs.client_for(cid)
        have = _media_list(hc)['isos' if kind == 'iso' else 'disks']
        if any((m.get('name') or '').lower() == name.lower() for m in have):
            return _err(f"'{name}' is already on this cluster", 409)
    except HyperCoreError as e:
        return _err(str(e), 502)
    t0, got = time.monotonic(), {'n': 0}
    uid = _upload_begin(cid, kind, name, size)
    log.info('upload of %s %s (%d bytes) to cluster %s started', kind, name, size, cid)
    hc_uuid = None
    try:
        if kind == 'iso':
            hc_uuid = hc.create_iso(name, size)
            _upload_uuid(uid, hc_uuid)
            hc.upload_iso(hc_uuid, _body_chunks(size, got), size)
            if got['n'] < size:
                raise UploadInterrupted(f'the upload ended after {got["n"]} of {size} bytes')
            tag = hc.ready_iso(hc_uuid)
            if tag:
                incremental.wait_task(hc, tag, 'ISO ready', 600)
            out = (jsonify({'ok': True, 'uuid': hc_uuid, 'name': name, 'size': size}), 201)
        else:
            out = _disk_upload(hc, name, size, got)
    except BaseException as e:                           # noqa: BLE001 — whatever stopped it, the upload is void
        log.warning('upload of %s %s to cluster %s failed after %d of %d bytes in %.0f s: %s; removing it from the cluster',
                    kind, name, cid, got['n'], size, time.monotonic() - t0, e)
        try:
            _void_upload(hc, kind, name, hc_uuid)
            _upload_end(uid)
        except Exception as ce:                          # noqa: BLE001 — left for the sweep at the next start
            _ACTIVE_UPLOADS.discard(uid)
            log.warning('could not remove the incomplete upload %s yet: %s', name, ce)
        if isinstance(e, (HyperCoreError, incremental.IncrementalError, UploadInterrupted)):
            return _err(str(e), 502)
        raise
    _upload_end(uid)
    log.info('upload of %s %s to cluster %s finished: %d bytes in %.0f s', kind, name, cid, size, time.monotonic() - t0)
    return out


def _disk_upload(hc, name: str, size: int, got: dict):
    """A disk image into the cluster. HyperCore converts a qcow2, vmdk or vhd(x) to its own format after receiving
    it: while it does, the image is listed as 'uploading-<name>', and the upload request itself may end in a 502
    from HyperCore's nginx or no answer at all although the image arrived (seen on 9.8, 2026-11-22). So after the
    body is sent, a 502/504 or a read timeout is not a failure as long as the image is there; then wait for the
    converted image, which has a new uuid. 201 with that uuid, or 202 {converting} when it takes longer."""
    import time
    import requests
    try:
        r = hc.http().put(f'{hc.base}/VirtualDisk/upload', params={'filename': name, 'filesize': size},
                          data=LengthStream(_body_chunks(size, got), size), timeout=(900, 120),
                          headers={'Content-Type': 'application/octet-stream'})
        answered = r.status_code
        if not r.ok and r.status_code not in (502, 504):
            raise HyperCoreError(f'disk image upload failed ({r.status_code}): {r.text[:200]}')
    except requests.exceptions.ReadTimeout:
        if got['n'] < size:
            raise UploadInterrupted(f'the upload ended after {got["n"]} of {size} bytes') from None
        answered = None                                  # the body went through; the answer did not come
    except requests.exceptions.RequestException as e:
        raise HyperCoreError(f'disk image upload failed: {e}') from e
    deadline = time.monotonic() + _CONVERT_WAIT_SECONDS
    seen_converting = False
    while True:
        mine = [d for d in _media_list(hc)['disks'] if d.get('name') == name]
        done = next((d for d in mine if not d.get('converting')), None)
        if done:
            return jsonify({'ok': True, 'uuid': done['uuid'], 'name': name, 'size': done.get('size') or size}), 201
        seen_converting = seen_converting or bool(mine)
        if not seen_converting and answered not in (200, 201):
            raise HyperCoreError(f'disk image upload failed: HyperCore answered {answered or "nothing"} and the image is not on the cluster')
        if time.monotonic() > deadline:
            return jsonify({'ok': True, 'converting': True, 'name': name,
                            'message': 'the cluster is still converting the image; it appears in the list when done'}), 202
        time.sleep(5)


@app.delete('/api/v1/media')
@_require_token
def media_delete():
    """?cluster=&kind=&uuid=  An ISO still in a CD-ROM is refused (eject it first)."""
    cid, kind, uuid = _cluster_arg(), request.args.get('kind'), (request.args.get('uuid') or '').strip()
    if not cid or kind not in _MEDIA_KINDS or not cluster_registry.is_uuid(uuid):
        return _err('cluster, kind and uuid are required')
    try:
        hc = jobs.client_for(cid)
        listed = _media_list(hc)
        item = next((m for m in listed['isos' if kind == 'iso' else 'disks'] if m.get('uuid') == uuid), None)
        if not item:
            return _err('not on this cluster', 404)
        if kind == 'iso' and item.get('in_use'):
            return _err('this ISO is inserted in ' + ', '.join(item['in_use']) + '; eject it first', 409)
        tag = hc.delete_iso(uuid) if kind == 'iso' else (hc._request('DELETE', f'/VirtualDisk/{uuid}') or {}).get('taskTag', '')
        if tag:
            incremental.wait_task(hc, tag, 'media delete', 600)
        return jsonify({'ok': True})
    except (HyperCoreError, incremental.IncrementalError) as e:
        return _err(str(e), 502)


# ---------------------------------------------------------------------- VMs
@app.get('/api/v1/notices')
@_require_token
def notices():
    """Warnings about the cluster that block nothing (a terminated HyperCore update), for the
    warning sign on its card in the dashboard. A muted notice is returned with its mute."""
    cid = _cluster_arg()
    if not cid:
        return _err('cluster required')
    out = _verify_notices(cid)
    try:
        pf = jobs.preflight(jobs.client_for(cid), cid, max_age=60)
    except HyperCoreError as e:
        return jsonify({'notices': out, 'unavailable': str(e)})
    w = pf.get('warning')
    if w:
        mute = db.get_notice_mute(cid, w['key'])
        out.append(dict(w, muted_until=mute['muted_until'].isoformat() if mute else None,
                        muted_by=mute['muted_by'] if mute else None))
    return jsonify({'notices': out})


def _verify_notices(cid: str) -> list:
    """Open verification alerts of the cluster's chains: a failed point is critical (that backup cannot be
    trusted), a chain not verified for twice its interval a warning."""
    try:
        alerts = db.open_verify_alerts(cid)
    except Exception:                                   # noqa: BLE001 — before migration 052
        return []
    out = []
    for a in alerts:
        if a['kind'] in ('test_failed', 'test_overdue'):
            out.append({'key': f"{a['kind']}:{a.get('vm_uuid')}", 'kind': a['kind'],
                        'severity': 'critical' if a['kind'] == 'test_failed' else 'warning', 'vm': a.get('vm_name'),
                        'detail': a.get('detail') or '', 'since': a['created_at'].isoformat() if a.get('created_at') else None})
            continue
        failed = a['kind'] == 'failed'
        out.append({'key': f"verify_{a['kind']}:{a['point_id'] if failed else a['chain_id']}",
                    'kind': f"verify_{a['kind']}", 'severity': 'critical' if failed else 'warning',
                    'vm': a.get('vm_name'), 'seq': a.get('seq'), 'chain_id': a.get('chain_id'),
                    'detail': a.get('detail') or '', 'since': a['created_at'].isoformat() if a.get('created_at') else None})
    return out


@app.post('/api/v1/notices/mute')
@_require_token
def mute_notice():
    """{key, days, muted_by}: mute that notice for 1-365 days; days 0 lifts the mute."""
    cid = _cluster_arg()
    b = request.get_json(silent=True) or {}
    key = str(b.get('key') or '').strip()
    if not cid or not key:
        return _err('cluster and key required')
    try:
        days = int(b.get('days'))
    except (TypeError, ValueError):
        return _err('days must be a whole number')
    if days == 0:
        db.clear_notice_mute(cid, key)
    elif 1 <= days <= 365:
        db.set_notice_mute(cid, key, days, (str(b.get('muted_by') or '').strip() or None))
    else:
        return _err('days must be between 1 and 365')
    return jsonify({'ok': True})


@app.post('/api/v1/protection')
@_require_token
def protection_rows():
    """Per VM: protected, last success/failure, late (plans/SPEC-public-api-v1.md 3.8), for the public API.
    Body: {vms: [{cluster_id, vm_uuid, vm_name}]} — the VMs the caller knows exist and may see (no HyperCore
    call here: the dashboard has the inventory from the collector)."""
    import protection
    b = request.get_json(silent=True) or {}
    vms = {}
    for v in b.get('vms') or []:
        cid, uuid = str(v.get('cluster_id') or ''), str(v.get('vm_uuid') or '')
        if cluster_registry.is_uuid(cid) and uuid:
            vms[(cid, uuid)] = v.get('vm_name') or ''
    cids = sorted({c for c, _ in vms})
    if not cids:
        return jsonify({'vms': []})
    rows = protection.vm_rows(db, cids, vms)
    for r in rows:
        for k in ('last_success', 'last_failure', 'expected_by', 'last_verified'):
            r[k] = _iso(r[k])
        if r.get('last_test_restore'):
            r['last_test_restore'] = dict(r['last_test_restore'], at=_iso(r['last_test_restore']['at']))
    return jsonify({'vms': rows})


def _iso(v):
    return v.isoformat() if v is not None and hasattr(v, 'isoformat') else v


@app.post('/api/v1/public/vuln-summary')
@_require_token
def public_vuln_summary():
    """Per VM open findings by severity (muted ones left out), decisions counted, operating systems (public API)."""
    import public_feed
    b = request.get_json(silent=True) or {}
    cids = [c for c in (b.get('clusters') or []) if cluster_registry.is_uuid(str(c))]
    vm = b.get('vm_uuid')
    if vm is not None and not re.fullmatch(r'[0-9A-Za-z-]{1,64}', str(vm)):
        return _err('vm_uuid is not a VM id')
    return jsonify({'vms': public_feed.summary(cids, vm)})


@app.post('/api/v1/public/findings')
@_require_token
def public_findings():
    """Findings in change order after a cursor (public API 3.11)."""
    import public_feed
    b = request.get_json(silent=True) or {}
    cids = [c for c in (b.get('clusters') or []) if cluster_registry.is_uuid(str(c))]
    try:
        after = int(b['after']) if b.get('after') is not None else None
        limit = max(1, min(int(b.get('limit') or 500), 1000))
        guard = max(0, min(int(b.get('guard_seconds') or 5), 60))
    except (TypeError, ValueError):
        return _err('after, limit and guard_seconds are whole numbers')
    sev = [x for x in (b.get('severity') or []) if x in public_feed.SEVERITIES]
    states = [x for x in (b.get('state') or ['open']) if x in ('open', 'fixed')] or ['open']
    vms = [str(v) for v in (b.get('vms') or []) if re.fullmatch(r'[0-9A-Za-z-]{1,64}', str(v))]
    rows, last = public_feed.findings(cids, vms=vms, severity=sev, kev=b.get('kev'), states=states, after=after,
                                      limit=limit, guard_seconds=guard)
    return jsonify({'findings': rows, 'last_seq': last})


@app.get('/api/v1/vms')
@_require_token
def vms():
    cid = _cluster_arg()
    if not cid:
        return _err('cluster is required')
    try:
        vm_list = jobs.client_for(cid).list_vms()
    except HyperCoreError as e:
        return _err(str(e), 502)
    scheduled = {s['vm_uuid']: dict(_ser(s), timezone=scheduler.plan_timezone(s)) for s in db.get_schedules(cid)}
    churn = {}
    try:
        # the newest snapshot of a VM carries blockCountDiff (1 MiB blocks) against the previous one:
        # a free indication of how much a VM changes, from HyperCore's own schedules or our anchors
        for snap in jobs.client_for(cid).list_snapshots():
            u = snap.get('domainUUID')
            if u and (u not in churn or (snap.get('timestamp') or 0) > churn[u]['at']):
                churn[u] = {'mib': snap.get('blockCountDiff'), 'at': snap.get('timestamp') or 0, 'label': snap.get('label')}
    except HyperCoreError:
        pass
    proxies = {p.get('vm_uuid') for p in db.get_proxies(cid) if p.get('vm_uuid')}
    for vm in vm_list:
        vm['schedule'] = scheduled.get(vm['uuid'])
        vm['safe_name'] = jobs.safe_name(vm['name'] or '')
        vm['churn'] = churn.get(vm['uuid'])
        vm['is_proxy'] = vm['uuid'] in proxies          # never backed up: left out of the pickers
    return jsonify(vm_list)


# ---------------------------------------------------------------- schedules
@app.get('/api/v1/plans')
@_require_token
def schedules():
    rows = []
    for s in db.get_schedules(_clusters_arg()):
        d = _ser(s)
        d['effective_base'] = jobs.effective_base(s)
        d['last_run'] = _ser(db.last_run_for(s['id']))
        d['timezone'] = scheduler.plan_timezone(s)           # the zone run_time is read in
        nxt = scheduler.next_run_time(s['id'])
        d['next_run'] = nxt.isoformat() if nxt else None
        rows.append(d)
    return jsonify(rows)


def _vm_of(cid: str, vm_uuid: str):
    """(the VM as HyperCore reports it, None) or (None, error response). A plan for a VM that does not exist
    was accepted and then failed every night; its name is taken from HyperCore, never from the request (it is
    the export prefix and the retention key)."""
    try:
        return jobs.client_for(cid).get_vm(vm_uuid), None
    except HyperCoreError as e:
        if e.status == 404 or (e.status == 0 and 'not found' in str(e).lower()):
            return None, _err('that VM does not exist on the cluster', 404)
        return None, _err(f'could not look up the VM on the cluster: {e}', 502)


def _valid_time(v: str) -> str | None:
    try:
        hh, mm = (v or '').split(':')
        hh, mm = int(hh), int(mm)
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return f'{hh:02d}:{mm:02d}'
    except ValueError:
        pass
    return None


@app.post('/api/v1/plans')
@_require_token
def schedules_add():
    b = request.get_json(silent=True) or {}
    cid = str(b.get('cluster_id') or '').strip()
    if not cluster_registry.is_uuid(cid) or not cluster_registry.get(cid):
        return _err('unknown cluster')
    run_time = _valid_time(b.get('run_time') or cfg_module.load().default_run_time)
    if not run_time:
        return _err('run_time must be HH:MM (24h)')
    vm_uuid = str(b.get('vm_uuid') or '').strip()
    if not vm_uuid:
        return _err('vm_uuid is required')
    if not str(b.get('path_uri_base') or '').strip() and not jobs.location_for_cluster(cid):
        return _err("no backup target is assigned to this cluster's folder; an admin adds one under Settings → Targets and assigns it with Backup target in the folder's menu in the cluster switcher")
    try:
        retention = max(1, int(b.get('retention') or cfg_module.load().default_retention))
        full_every_n = max(1, int(b.get('full_every_n') or 14))
        retention_days = int(b['retention_days']) if b.get('retention_days') not in (None, '', 0, '0') else None
    except (TypeError, ValueError):
        return _err('retention, full_every_n and retention_days must be numbers')
    mode = str(b.get('mode') or '').strip() or ('incremental' if any(p.get('vm_uuid') for p in db.get_proxies(cid, enabled_only=True)) else 'export')
    if mode not in ('export', 'incremental'):
        return _err("mode must be 'export' or 'incremental'")
    if mode == 'export' and _target_is_nfs(cid, b.get('path_uri_base')):
        return _err(jobs.smb_only_error('Export mode'))
    if mode == 'incremental' and not any(p.get('vm_uuid') for p in db.get_proxies(cid, enabled_only=True)):
        return _err('incremental plans need a registered backup proxy for this cluster (Settings → Targets → Backup proxies)')
    if db.is_proxy_vm(cid, vm_uuid):
        return _err('backup proxies are not backed up: a lost proxy is redeployed, and its stored keys must not live on in a backup')
    vm, err = _vm_of(cid, vm_uuid)
    if err:
        return err
    try:
        sid = db.add_schedule(cluster_id=cid, vm_uuid=vm['uuid'] or vm_uuid, vm_name=vm.get('name') or vm_uuid,
                              path_uri_base=str(b.get('path_uri_base') or '').strip(), smb_user=b.get('smb_user'),
                              smb_password=b.get('smb_password'), prune_path=b.get('prune_path'),
                              retention=retention, run_time=run_time, compress=bool(b.get('compress')),
                              mode=mode, full_every_n=full_every_n, retention_days=retention_days)
    except Exception as e:
        if 'duplicate key' in str(e):
            return _err('this VM already has a schedule on this cluster', 409)
        return _err(str(e), 500)
    scheduler.sync_jobs()
    return jsonify({'ok': True, 'id': sid}), 201


@app.put('/api/v1/plans/<int:sid>')
@_require_token
def schedules_update(sid):
    if not db.get_schedule(sid):
        return _err('schedule not found', 404)
    b = request.get_json(silent=True) or {}
    fields = {}
    if 'run_time' in b:
        rt = _valid_time(b['run_time'])
        if not rt:
            return _err('run_time must be HH:MM (24h)')
        fields['run_time'] = rt
    if 'retention' in b:
        try:
            fields['retention'] = max(1, int(b['retention']))
        except (TypeError, ValueError):
            return _err('retention must be a number')
    for k in ('path_uri_base', 'smb_user', 'prune_path', 'smb_password'):
        if k in b:
            fields[k] = b[k]
    for k in ('compress', 'enabled'):
        if k in b:
            fields[k] = bool(b[k])
    if 'mode' in b:
        if b['mode'] not in ('export', 'incremental'):
            return _err("mode must be 'export' or 'incremental'")
        cur = db.get_schedule(sid)
        if b['mode'] == 'export' and _target_is_nfs(cur['cluster_id'], b.get('path_uri_base', cur.get('path_uri_base'))):
            return _err(jobs.smb_only_error('Export mode'))
        fields['mode'] = b['mode']
    if 'full_every_n' in b:
        try:
            fields['full_every_n'] = max(1, int(b['full_every_n']))
        except (TypeError, ValueError):
            return _err('full_every_n must be a number')
    if 'retention_days' in b:
        try:
            fields['retention_days'] = int(b['retention_days']) if b['retention_days'] not in (None, '', 0, '0') else None
        except (TypeError, ValueError):
            return _err('retention_days must be a number')
    plan = db.get_schedule(sid)
    detached = bool(plan.get('policy_id')) and any(k != 'enabled' for k in fields)
    if detached:
        fields['policy_id'] = None          # editing a member's own schedule takes it out of its backup schedule
    db.update_schedule(sid, **fields)
    scheduler.sync_jobs()
    return jsonify({'ok': True, 'detached': detached})


@app.post('/api/v1/plans/<int:sid>/toggle')
@_require_token
def schedules_toggle(sid):
    if not db.get_schedule(sid):
        return _err('schedule not found', 404)
    db.toggle_schedule(sid)
    scheduler.sync_jobs()
    return jsonify({'ok': True})


@app.delete('/api/v1/plans/<int:sid>')
@_require_token
def schedules_delete(sid):
    db.delete_schedule(sid)
    scheduler.sync_jobs()
    return jsonify({'ok': True})


@app.post('/api/v1/plans/<int:sid>/run')
@_require_token
def schedules_run(sid):
    if not db.get_schedule(sid):
        return _err('schedule not found', 404)
    scheduler.run_now(sid)
    return jsonify({'ok': True})


# --------------------------------------------------------- backup schedules
# A backup schedule ("policy") belongs to the folder of the selected cluster and lists members from
# every cluster in that folder. Members are added from the cluster they live on.
def _target_is_nfs(cluster_id: str | None, own_base: str | None = None) -> bool:
    """True when the cluster's folder target (or, without one, a plan's own legacy destination) is NFS."""
    loc = jobs.location_for_cluster(cluster_id) if cluster_id else None
    return jobs.is_nfs(loc['base'] if loc else own_base)


def _scope():
    """(folder_id, error response) for the selected cluster."""
    cid = _cluster_arg()
    if not cid:
        return None, _err('cluster is required')
    known, folder = db.folder_of_cluster(cid)
    if not known:
        return None, _err('unknown cluster')
    return folder, None


def _policy_in_scope(pid: int):
    folder, err = _scope()
    if err:
        return None, err
    pol = db.get_policy(pid)
    if not pol or pol['folder_id'] != folder:
        return None, _err('schedule not found', 404)
    return pol, None


def _policy_fields(b: dict, creating: bool, kind: str | None = None) -> dict:
    """Validated policy fields from a request body; raises recurrence.RecurrenceError (or ValueError).
    `kind`: the existing policy's kind on an update."""
    f = {}
    if creating or 'name' in b:
        name = str(b.get('name') or '').strip()
        if not name or len(name) > 80:
            raise ValueError('name is required (at most 80 characters)')
        f['name'] = name
    if creating:
        if b.get('kind') not in ('incremental', 'export'):
            raise ValueError("kind must be 'incremental' or 'export'")
        f['kind'] = b['kind']
    if 'timezone' in b and b['timezone']:
        recurrence.zone(b['timezone'])
        f['timezone'] = b['timezone']
    if creating or 'rrule' in b:
        f['rrule'] = recurrence.normalise_rule(b.get('rrule') or 'FREQ=DAILY')
    if b.get('starts_on'):
        f['starts_on'] = date.fromisoformat(str(b['starts_on'])[:10])
    for k, default in (('window_open', '22:00'), ('preferred_finish', '06:00')):
        if creating or k in b:
            v = _valid_time(b.get(k) or default)
            if not v:
                raise ValueError(f'{k} must be HH:MM (24h)')
            f[k] = v
    if 'buffer_minutes' in b:
        f['buffer_minutes'] = min(720, max(0, int(b['buffer_minutes'])))
    if 'blackouts' in b:
        f['blackouts'] = recurrence.normalise_blackouts(b['blackouts'])
    if 'retention' in b:
        f['retention'] = max(1, int(b['retention']))
    if 'retention_days' in b:
        f['retention_days'] = int(b['retention_days']) if b['retention_days'] not in (None, '', 0, '0') else None
    if 'full_every_n' in b:
        f['full_every_n'] = max(1, int(b['full_every_n']))
    for k in ('compress', 'enabled'):
        if k in b:
            f[k] = bool(b[k])
    if 'full_rrule' in b:
        f['full_rrule'] = recurrence.normalise_rule(b['full_rrule']) if str(b['full_rrule'] or '').strip() else None
    if 'full_kind' in b:
        if b['full_kind'] not in ('real', 'synthetic'):
            raise ValueError("full_kind must be 'real' or 'synthetic'")
        f['full_kind'] = b['full_kind']
    if f.get('full_rrule') and f.get('kind', kind) == 'export':
        raise ValueError('export schedules have no full rule: every export is a full copy')
    return f


def _policy_out(pol: dict, now: datetime) -> dict:
    d = _ser(pol)
    members = db.policy_members(pol['id'])
    d['members'] = []
    for m in members:
        last = db.last_run_for(m['id'])
        d['members'].append({'id': m['id'], 'vm_name': m['vm_name'], 'vm_uuid': m['vm_uuid'], 'cluster_id': m['cluster_id'],
                             'cluster_name': m['cluster_name'], 'enabled': m['enabled'], 'last_run': _ser(last)})
    try:
        d['next'] = recurrence.preview(pol, now, 3)
        w = recurrence.current_window(pol, now)
        d['open_now'] = bool(w) and not recurrence.in_blackout(pol, now)
    except recurrence.RecurrenceError as e:
        d['next'], d['open_now'], d['rule_error'] = [], False, str(e)
    occ = db.last_occurrence(pol['id'])
    d['last_occurrence'] = dict(_ser(db.occurrence_summary(pol['id'], occ)), occurrence=occ.isoformat()) if occ else None
    try:
        night = policies.night_view(pol, now) if d['members'] and not d.get('rule_error') else None
    except Exception:                                   # noqa: BLE001 — a summary is never worth failing the list over
        log.exception('night summary of policy %s failed', pol['id'])
        night = None
    d['night'] = None if night is None else _plain({
        'occurrence': night['occurrence'], 'open': night['open'], 'end': night['end'], 'target': night['target'],
        'finish': night['finish'], 'overrun_seconds': night['overrun_seconds'], 'full': night['full'],
        'learned': sum(1 for i in night['items'] if i['learned']), 'members': len(night['items'])})
    for m in d['members']:
        it = next((i for i in (night or {}).get('items', []) if i['plan_id'] == m['id']), None)
        m['prediction'] = _plain({k: it[k] for k in ('learned', 'seconds', 'samples', 'needed', 'planned_start', 'predicted_finish')}) if it else None
    return d


@app.get('/api/v1/policies')
@_require_token
def policies_list():
    folder, err = _scope()
    if err:
        return err
    now = datetime.now(timezone.utc)
    return jsonify({'folder_id': folder, 'folder_name': db.folder_name(folder) if folder else None,
                    'policies': [_policy_out(p, now) for p in db.get_policies(folder)]})


@app.get('/api/v1/policies/<int:pid>/night')
@_require_token
def policies_night(pid):
    """The plan of the open night (or of the next one, ?which=next): per member the slot, planned
    start, predicted finish, whether it is learned, and what ran."""
    pol, err = _policy_in_scope(pid)
    if err:
        return err
    night = policies.night_view(pol, datetime.now(timezone.utc), 'next' if request.args.get('which') == 'next' else 'current')
    return jsonify(_plain(night))


@app.post('/api/v1/policies/preview')
@_require_token
def policies_preview():
    b = request.get_json(silent=True) or {}
    try:
        f = _policy_fields(dict(b, name=b.get('name') or 'preview', kind=b.get('kind') or 'incremental'), True)
    except (ValueError, TypeError) as e:
        return _err(str(e))
    f.setdefault('timezone', b.get('timezone') or 'UTC')
    f.setdefault('blackouts', [])
    try:
        count = max(1, min(int(b.get('count') or 10), 100))
    except (TypeError, ValueError):
        return _err('count must be a whole number')
    return jsonify({'windows': recurrence.preview(f, datetime.now(timezone.utc), count)})


@app.post('/api/v1/policies')
@_require_token
def policies_add():
    folder, err = _scope()
    if err:
        return err
    b = request.get_json(silent=True) or {}
    try:
        f = _policy_fields(b, True)
    except (ValueError, TypeError) as e:
        return _err(str(e))
    if f.get('kind') == 'export' and _target_is_nfs(_cluster_arg()):
        return _err(jobs.smb_only_error('An export schedule'))
    if 'timezone' not in f:
        c = cluster_registry.get(_cluster_arg())
        f['timezone'] = scheduler.plan_timezone({'cluster_timezone': c.effective_timezone if c else None})
    pid = db.add_policy(folder, **f)
    return jsonify({'ok': True, 'id': pid}), 201


@app.put('/api/v1/policies/<int:pid>')
@_require_token
def policies_update(pid):
    pol, err = _policy_in_scope(pid)
    if err:
        return err
    try:
        f = _policy_fields(request.get_json(silent=True) or {}, False, pol['kind'])
    except (ValueError, TypeError) as e:
        return _err(str(e))
    db.update_policy(pid, **f)
    return jsonify({'ok': True})


@app.post('/api/v1/policies/<int:pid>/toggle')
@_require_token
def policies_toggle(pid):
    pol, err = _policy_in_scope(pid)
    if err:
        return err
    db.toggle_policy(pid)
    return jsonify({'ok': True})


@app.post('/api/v1/policies/<int:pid>/run')
@_require_token
def policies_run_now(pid):
    """Run every active member once now, regardless of the window and the blackouts (still one
    run per proxy at a time). The dispatcher picks it up within a minute."""
    pol, err = _policy_in_scope(pid)
    if err:
        return err
    if not policies.active_members(pol):
        return _err('the schedule has no active members')
    if pol.get('manual_at'):
        return _err('a manual run of this schedule is already in progress', 409)
    db.set_manual(pid, datetime.now(timezone.utc))
    return jsonify({'ok': True})


@app.delete('/api/v1/policies/<int:pid>')
@_require_token
def policies_delete(pid):
    pol, err = _policy_in_scope(pid)
    if err:
        return err
    db.delete_policy(pid)
    scheduler.sync_jobs()
    return jsonify({'ok': True})


@app.post('/api/v1/policies/<int:pid>/members')
@_require_token
def policies_add_member(pid):
    """Add a VM of the selected cluster. Its existing plan joins the schedule (the chain continues;
    the newest assignment wins, so it leaves any other schedule); otherwise a plan is created."""
    pol, err = _policy_in_scope(pid)
    if err:
        return err
    b = request.get_json(silent=True) or {}
    cid = str(b.get('cluster_id') or _cluster_arg() or '').strip()
    if db.folder_of_cluster(cid) != (True, pol['folder_id']):
        return _err("the VM's cluster is not in this schedule's folder")
    vm_uuid = str(b.get('vm_uuid') or '').strip()
    if not vm_uuid:
        return _err('vm_uuid is required')
    if not jobs.location_for_cluster(cid):
        return _err("no backup target is assigned to this cluster's folder; an admin adds one under Settings → Targets and assigns it with Backup target in the folder's menu in the cluster switcher")
    if pol['kind'] == 'incremental' and not any(p.get('vm_uuid') for p in db.get_proxies(cid, enabled_only=True)):
        return _err('backup schedules need a registered backup proxy on the cluster (Settings → Targets → Backup proxies)')
    if db.is_proxy_vm(cid, vm_uuid):
        return _err('backup proxies are not backed up: a lost proxy is redeployed, and its stored keys must not live on in a backup')
    vm, err = _vm_of(cid, vm_uuid)
    if err:
        return err
    vm_uuid, vm_name = vm.get('uuid') or vm_uuid, vm.get('name') or vm_uuid
    plan = db.plan_for_vm(cid, vm_uuid)
    moved_from = plan.get('policy_name') if plan and plan.get('policy_id') not in (None, pid) else None
    if plan is None:
        sid = db.add_schedule(cluster_id=cid, vm_uuid=vm_uuid, vm_name=vm_name, path_uri_base='', prune_path='',
                              retention=pol['retention'], run_time=cfg_module.load().default_run_time, compress=pol['compress'],
                              mode=pol['kind'], full_every_n=pol['full_every_n'], retention_days=pol['retention_days'])
    else:
        sid = plan['id']
    db.assign_plan(sid, pid)
    scheduler.sync_jobs()
    return jsonify({'ok': True, 'plan_id': sid, 'adopted': plan is not None, 'moved_from': moved_from,
                    'mode_changed': bool(plan and plan.get('mode') != pol['kind'])}), 201


@app.delete('/api/v1/policies/<int:pid>/members/<int:sid>')
@_require_token
def policies_remove_member(pid, sid):
    """The VM keeps its plan, paused, with its chain; it can be resumed as a plan of its own."""
    pol, err = _policy_in_scope(pid)
    if err:
        return err
    plan = db.get_schedule(sid)
    if not plan or plan.get('policy_id') != pid:
        return _err('not a member of this schedule', 404)
    db.release_plan(sid)
    scheduler.sync_jobs()
    return jsonify({'ok': True})


# --------------------------------------------------------------------- runs
@app.get('/api/v1/runs')
@_require_token
def runs():
    sid = request.args.get('schedule_id', type=int)
    limit = max(1, min(request.args.get('limit', 50, type=int), 500))
    return jsonify({
        'runs':     [_ser(r) for r in db.get_runs(_clusters_arg(), sid, limit)],
        'imports':  [] if sid else [_ser(i) for i in db.get_imports(_clusters_arg(), limit)],
        'restores': [] if sid else [_ser(r) for r in db.get_restores(_clusters_arg(), limit)],
        'verifications': [] if sid else _verify_history(limit),
    })


def _verify_history(limit: int) -> list:
    cids = _clusters_arg()
    if cids is None:
        return []
    try:
        return [_ser(v) for v in db.verify_runs(cids if isinstance(cids, list) else [cids], limit)]
    except Exception:                                   # noqa: BLE001 — before migration 052
        return []


@app.get('/api/v1/runs/status')
@_require_token
def runs_status():
    """Light snapshot the dashboard polls while anything is running."""
    sid = request.args.get('schedule_id', type=int)
    runs_ = [{'id': r['id'], 'status': r['status'], 'message': r['message'] or '', 'vm_uuid': r.get('vm_uuid'),
              'cluster_id': r.get('cluster_id')}
             for r in db.get_runs(_clusters_arg(), sid, 50)]
    imps = [] if sid else [{'id': i['id'], 'status': i['status'], 'message': i['message'] or '', 'cluster_id': i.get('cluster_id')}
                           for i in db.get_imports(_clusters_arg(), 50)]
    rsts = [] if sid else [{'id': i['id'], 'status': i['status'], 'message': i['message'] or '', 'vm_uuid': i.get('vm_uuid'),
                            'cluster_id': i.get('cluster_id')}
                           for i in db.get_restores(_clusters_arg(), 50)]
    return jsonify({'runs': runs_, 'imports': imps, 'restores': rsts, 'active': any(x['status'] == 'RUNNING' for x in (*runs_, *imps, *rsts))})


# ------------------------------------------------------------------ imports
def _folder_source(target_cluster):
    """(base, user, password) of the share assigned to the target cluster's folder, or None."""
    loc = jobs.location_for_cluster(target_cluster.cluster_id) if target_cluster else None
    return (loc['base'], loc['user'], loc['password']) if loc else None


def _scope_clusters(cluster) -> list[str]:
    """The clusters whose saved locations an import onto `cluster` may reuse: those of its folder, or the
    cluster alone when it has no folder."""
    if cluster is None:
        return []
    if not getattr(cluster, 'folder_id', None):
        return [cluster.cluster_id]
    return [c['cluster_id'] for c in db.folder_clusters(cluster.folder_id)] or [cluster.cluster_id]


def _resolve_source(b: dict, target_cluster):
    """(base_uri, user, password). A saved location (known_id -> schedule) keeps its credentials
    server-side; only a plan of the target cluster's own folder qualifies, and the path is scoped to
    that folder's tenant directory, so an import can only pick up exports of the same HyperCore
    Manager folder. A manually typed source is used as typed, with the credentials sent along
    (admin-only route). Raises ValueError for a saved location outside that scope."""
    if not b.get('known_id') and not str(b.get('source_uri') or '').strip():
        src = _folder_source(target_cluster)
        if src:
            return src
    known_id = b.get('known_id')
    if known_id:
        try:
            sched = db.get_schedule(int(known_id))
        except (TypeError, ValueError):
            sched = None
        if not sched or str(sched['cluster_id']) not in _scope_clusters(target_cluster):
            raise ValueError("unknown saved location for this cluster's folder")
        if (sched['path_uri_base'] or '').lower().startswith('smb://'):
            password = db.decrypt_password(sched['smb_pass_enc']) if sched['smb_pass_enc'] else ''
            base = f"{sched['path_uri_base'].rstrip('/')}/{jobs.tenant_slug(target_cluster)}"
            return base, sched['smb_user'] or '', password
    return str(b.get('source_uri') or '').strip(), str(b.get('smb_user') or '').strip(), b.get('smb_password') or ''


@app.get('/api/v1/import/known')
@_require_token
def import_known():
    cid = _cluster_arg()
    cluster = cluster_registry.get(cid) if cid else None
    tenant = jobs.tenant_slug(cluster)
    rows = []
    for r in db.get_known_smb_locations(_scope_clusters(cluster)):
        d = _ser(r)
        d['tenant'] = tenant
        d['effective_base'] = f"{r['path_uri_base'].rstrip('/')}/{tenant}"
        rows.append(d)
    return jsonify(rows)


@app.post('/api/v1/import/browse')
@_require_token
def import_browse():
    cid = _cluster_arg()
    try:
        base, user, password = _resolve_source(request.get_json(silent=True) or {}, cluster_registry.get(cid) if cid else None)
    except ValueError as e:
        return _err(str(e))
    if not base:
        return _err("no share is assigned to this cluster's folder")
    if jobs.is_nfs(base):
        return _err(jobs.smb_only_error('Import'))
    if not base.lower().startswith('smb://'):
        return _err('Browsing is only available for smb:// shares.')
    try:
        return jsonify({'folders': jobs.smb_list_dirs(base, user, password)})
    except HyperCoreError as e:
        return _err(str(e), 502)


@app.post('/api/v1/import/start')
@_require_token
def import_start():
    b = request.get_json(silent=True) or {}
    cid = str(b.get('cluster_id') or '').strip()
    cluster = cluster_registry.get(cid) if cluster_registry.is_uuid(cid) else None
    if not cluster:
        return _err('unknown target cluster')
    try:
        base, smb_user, smb_password = _resolve_source(b, cluster)
    except ValueError as e:
        return _err(str(e))
    base = base.rstrip('/')
    folder = str(b.get('source_folder') or '').strip().strip('/')
    if folder and ('..' in folder or '/' in folder or '\\' in folder):
        return _err('source_folder must be one folder name from the browse list')
    if not base:
        return _err('a source path is required')
    if jobs.is_nfs(base):
        return _err(jobs.smb_only_error('Import'))
    source_uri = f'{base}/{folder}' if folder else base
    if not smb_user and '@' not in source_uri.split('//', 1)[-1].split('/', 1)[0] \
            and not jobs.under_location(source_uri, (jobs.location_for_cluster(cid) or {}).get('base')):
        # the folder target's stored credentials are only ever used inside that folder's own directory
        return _err("a source outside this folder's target needs smb_user and smb_password")
    target_name = str(b.get('target_name') or '').strip()
    effective = target_name or jobs.derive_name(folder)
    if effective:
        try:
            existing = {(v['name'] or '').lower() for v in jobs.client_for(cid).list_vms()}
        except HyperCoreError as e:
            return _err(f"Could not verify VM names on '{cluster.name}' ({e}); import not started.", 502)
        if effective.lower() in existing:
            return _err(f"'{cluster.name}' already has a VM named '{effective}'. Enter a different target name.", 409)
    iid = db.add_import(cid, source_uri, smb_user, smb_password, target_name)
    scheduler.run_import(iid)
    return jsonify({'ok': True, 'id': iid}), 201


# ------------------------------------------------------------------- shares
@app.get('/api/v1/targets')
@_require_token
def shares_list():
    return jsonify([_ser(r) for r in db.get_shares()])


def _share_body(b: dict):
    return {k: str(b.get(k) or '') for k in ('name', 'uri_base', 'username', 'password', 'prune_path')}


@app.post('/api/v1/targets')
@_require_token
def shares_add():
    f = _share_body(request.get_json(silent=True) or {})
    if not f['name'].strip() or not f['uri_base'].strip():
        return _err('name and uri_base are required')
    if not f['uri_base'].strip().lower().startswith(('smb://', 'nfs://')):
        return _err('uri_base must start with smb:// or nfs://')
    try:
        sid = db.add_share(f['name'], f['uri_base'], f['username'], f['password'], f['prune_path'])
    except Exception as e:
        if 'duplicate key' in str(e):
            return _err('a share with that name already exists', 409)
        return _err(str(e), 500)
    return jsonify({'ok': True, 'id': sid}), 201


@app.put('/api/v1/targets/<int:sid>')
@_require_token
def shares_update(sid):
    if not db.get_share(sid):
        return _err('share not found', 404)
    b = request.get_json(silent=True) or {}
    fields = {k: b[k] for k in ('name', 'uri_base', 'username', 'password', 'prune_path') if k in b}
    if 'uri_base' in fields and not str(fields['uri_base']).strip().lower().startswith(('smb://', 'nfs://')):
        return _err('uri_base must start with smb:// or nfs://')
    try:
        if 'default_for_unfiled' in b:
            db.set_default_share(sid if b['default_for_unfiled'] else None)
        db.update_share(sid, **fields)
    except Exception as e:
        if 'duplicate key' in str(e):
            return _err('a share with that name already exists', 409)
        return _err(str(e), 500)
    return jsonify({'ok': True})


@app.delete('/api/v1/targets/<int:sid>')
@_require_token
def shares_delete(sid):
    n = db.chains_on_target(sid)
    if n:
        # deleting it would set their target_id NULL: the catalogue loses where the data is, the data stays
        return _err(f'{n} backup chain(s) still live on this target; delete them first (Restore points), '
                    'or assign another target to the folder and let them expire', 409)
    db.delete_share(sid)          # folders referencing it fall back to no share (ON DELETE SET NULL)
    return jsonify({'ok': True})


@app.post('/api/v1/targets/<int:sid>/test')
@_require_token
def shares_test(sid):
    """List the share root with the stored credentials (SMB); NFS reports the mount path state."""
    share = db.get_share(sid, with_secret=True)
    if not share:
        return _err('share not found', 404)
    base = share['uri_base']
    if base.lower().startswith('smb://'):
        try:
            folders = jobs.smb_list_dirs(base, share.get('username') or '', share.get('password') or None)
        except HyperCoreError as e:
            return jsonify({'ok': False, 'error': str(e)})
        return jsonify({'ok': True, 'folders': folders})
    import os
    pp = share.get('prune_path')
    return jsonify({'ok': bool(pp and os.path.isdir(pp)),
                    'error': None if pp and os.path.isdir(pp) else 'NFS shares need a mount path inside the backup container for pruning.'})


@app.post('/api/v1/targets/probe')
@_require_token
def shares_probe():
    """Test credentials from the add/edit form before saving."""
    f = _share_body(request.get_json(silent=True) or {})
    if not f['uri_base'].strip().lower().startswith('smb://'):
        return jsonify({'ok': True, 'folders': [], 'note': 'only SMB shares can be probed'})
    try:
        return jsonify({'ok': True, 'folders': jobs.smb_list_dirs(f['uri_base'].strip(), f['username'], f['password'] or None)})
    except HyperCoreError as e:
        return jsonify({'ok': False, 'error': str(e)})


# ------------------------------------------------------------------ proxies
@app.get('/api/v1/proxies')
@_require_token
def proxies_list():
    return jsonify([_ser(p) for p in db.get_proxies(None if request.args.get('all') else _cluster_arg())])


@app.post('/api/v1/proxies')
@_require_token
def proxies_add():
    b = request.get_json(silent=True) or {}
    cid = str(b.get('cluster_id') or '').strip()
    if not cluster_registry.is_uuid(cid) or not cluster_registry.get(cid):
        return _err('unknown cluster')
    url = str(b.get('url') or '').strip().rstrip('/')
    if not url.startswith(('http://', 'https://')):
        return _err('url must start with http:// or https://')
    name = str(b.get('name') or '').strip() or url
    fp = normalise_fingerprint(b.get('tls_fingerprint'))
    if url.startswith('https://') and not fp and not b.get('tls_verify'):
        try:
            fp = certificate_fingerprint(url)          # pin whatever the proxy presents right now (TOFU)
        except Exception as e:                          # noqa: BLE001
            return _err(f'could not read the proxy certificate: {e}', 502)
    try:
        pid = db.add_proxy(cid, name, url, b.get('token'), kind=(b.get('kind') or 'remote'), tls_fingerprint=fp,
                           tls_verify=bool(b.get('tls_verify')))
    except Exception as e:
        if 'duplicate key' in str(e):
            return _err('this proxy URL is already registered for the cluster', 409)
        return _err(str(e), 500)
    result = incremental.probe_proxy(pid)
    return jsonify({'ok': True, 'id': pid, 'probe': result, 'tls_fingerprint': fp}), 201


@app.put('/api/v1/proxies/<int:pid>')
@_require_token
def proxies_update(pid):
    if not db.get_proxy(pid):
        return _err('proxy not found', 404)
    b = request.get_json(silent=True) or {}
    fields = {k: b[k] for k in ('name', 'url', 'kind', 'vm_uuid', 'tls_verify', 'enabled', 'token') if k in b}
    if 'tls_fingerprint' in b:
        fields['tls_fingerprint'] = normalise_fingerprint(b['tls_fingerprint'])
    if 'url' in fields:
        fields['url'] = str(fields['url']).strip().rstrip('/')
    db.update_proxy(pid, **fields)
    return jsonify({'ok': True})


@app.delete('/api/v1/proxies/<int:pid>')
@_require_token
def proxies_delete(pid):
    """Remove a proxy registration; with ?vm=delete also power off and delete the VM it ran on
    (only a VM this service deployed, see incremental.remove_proxy_vm). A proxy of kind 'local'
    runs in the stack itself and never has a VM to delete."""
    p = db.get_proxy(pid)
    if not p:
        return _err('proxy not found', 404)
    vm = 'kept'
    if request.args.get('vm') == 'delete' and p.get('vm_uuid') and p.get('kind') != 'local':
        try:
            vm = incremental.remove_proxy_vm(jobs.client_for(p['cluster_id']), p['vm_uuid'])
        except (incremental.IncrementalError, HyperCoreError) as e:
            db.delete_proxy(pid)
            return _err(f'proxy removed, VM kept: {e}', 502)
    db.delete_proxy(pid)
    return jsonify({'ok': True, 'vm': vm, 'vm_uuid': p.get('vm_uuid')})


@app.get('/api/v1/proxies/image')
@_require_token
def proxies_image():
    """The proxy image this installation can push: {version, tag, available, detail}."""
    return jsonify(proxy_image.stack_image())


@app.post('/api/v1/proxies/<int:pid>/update')
@_require_token
def proxies_update_image(pid):
    """Push the installation's proxy image to a registered proxy; the VM restarts the container on
    it. Runs in the background (the transfer and restart take minutes); the proxy's status shows
    'updating' until it answers on the new version."""
    if not db.get_proxy(pid):
        return _err('proxy not found', 404)
    try:
        pre = proxy_image.prepare(pid, info=lambda: proxy_image.stack_image(max_age=0))
    except ProxyError as e:
        return _err(str(e), 409 if 'job is running' in str(e) else 400)
    if pre.get('skipped'):
        return jsonify({'ok': True, 'skipped': pre['skipped'], 'version': pre.get('version')})
    scheduler.run_proxy_update(pid)
    return jsonify({'ok': True, 'version': pre['stack'].get('version')}), 202


@app.post('/api/v1/proxies/<int:pid>/test')
@_require_token
def proxies_test(pid):
    if not db.get_proxy(pid):
        return _err('proxy not found', 404)
    try:
        return jsonify(incremental.probe_proxy(pid))
    except (incremental.IncrementalError, ProxyError, HyperCoreError) as e:
        return jsonify({'ok': False, 'error': str(e)})


@app.get('/api/v1/proxies/<int:pid>/logs')
@_require_token
def proxies_logs(pid):
    """The proxy's support bundle (zip): its log, recent jobs, open mounts and system state."""
    from flask import Response
    proxy = db.get_proxy(pid, with_secret=True)
    if not proxy:
        return _err('proxy not found', 404)
    try:
        data, name = incremental.proxy_client_for(proxy).support_bundle()
    except ProxyError as e:
        return _err(str(e), 502)
    name = ''.join(c for c in name if c.isalnum() or c in '-_.') or 'hcm-proxy-logs.zip'
    return Response(data, mimetype='application/zip', headers={'Content-Disposition': f'attachment; filename="{name}"'})


_BENCH: dict[int, dict] = {}          # proxy id -> {job_id, started_at, target}


@app.post('/api/v1/proxies/<int:pid>/bench')
@_require_token
def proxies_bench(pid):
    """Measure the proxy's throughput onto a target (the one assigned to its cluster, or
    body.target_id). body: {target_id?, size_mib? (default 512), profile?: write|restore, modes?: [...]}.
    Returns the proxy job id;
    GET the same path follows it."""
    p = db.get_proxy(pid, with_secret=True)
    if not p:
        return _err('proxy not found', 404)
    b = request.get_json(silent=True) or {}
    share = db.get_share(int(b['target_id']), with_secret=True) if str(b.get('target_id') or '').isdigit() else db.share_for_cluster(p['cluster_id'])
    if not share:
        return _err("no backup target is assigned to this proxy's cluster; assign one to its folder first")
    try:
        body = {'target': {'uri': share['uri_base'], 'username': share.get('username'), 'password': share.get('password')},
                'size_mib': max(16, min(int(b.get('size_mib') or 512), 8192)), 'profile': b.get('profile') or 'write'}
        if isinstance(b.get('modes'), list):
            body['modes'] = [str(m) for m in b['modes']]
        jid = incremental.proxy_client_for(p).submit('bench', body)
    except (ProxyError, ValueError) as e:
        return _err(str(e), 502)
    _BENCH[pid] = {'job_id': jid, 'started_at': db.now_utc().isoformat(), 'target': share.get('name')}
    return jsonify({'ok': True, 'job_id': jid, 'target': share.get('name')}), 202


@app.get('/api/v1/proxies/<int:pid>/bench')
@_require_token
def proxies_bench_status(pid):
    e = _BENCH.get(pid)
    if not e:
        return jsonify({'state': 'idle'})
    p = db.get_proxy(pid, with_secret=True)
    if not p:
        return _err('proxy not found', 404)
    try:
        j = incremental.proxy_client_for(p).job(e['job_id'])
    except ProxyError as ex:
        return _err(str(ex), 502)
    return jsonify({'state': j.get('state'), 'progress': j.get('progress') or {}, 'result': j.get('result'), 'error': j.get('error'),
                    'target': e['target'], 'started_at': e['started_at']})


# ------------------------------------------------------------ chains/points
@app.get('/api/v1/chains')
@_require_token
def chains_list():
    rows = []
    intervals: dict = {}
    for ch in db.get_chains(_clusters_arg(), vm_uuid=request.args.get('vm_uuid') or None):
        d = _ser(ch)
        d.pop('active_clones', None)
        f = ch.get('folder_id')
        if f not in intervals:
            try:
                intervals[f] = int(db.verify_settings(f)['interval_days'] or 0)
            except Exception:                           # noqa: BLE001 — before migration 052
                intervals[f] = 0
        d['verify_interval_days'] = intervals[f]
        rows.append(d)
    return jsonify(rows)


# ----------------------------------------------------------- test restores
def _test_plan_fields(b: dict, creating: bool) -> dict:
    f = {}
    if creating or 'name' in b:
        name = str(b.get('name') or '').strip()
        if not name or len(name) > 100:
            raise ValueError('a name is required (at most 100 characters)')
        f['name'] = name
    ints = {'interval_days': (1, 90), 'random_count': (0, 50), 'rest_weeks': (1, 52), 'timeout_minutes': (2, 120)}
    for k, (lo, hi) in ints.items():
        if k in b:
            try:
                v = int(b[k])
            except (TypeError, ValueError):
                raise ValueError(f'{k} must be a whole number') from None
            if not lo <= v <= hi:
                raise ValueError(f'{k} must be between {lo} and {hi}')
            f[k] = v
    for k, (lo, hi) in {'keep_failed_hours': (1, 168), 'byte_budget_gb': (1, 1000000)}.items():
        if k in b:                                       # empty / null: the option is off
            if b[k] in (None, '', 0, '0', False):
                f[k] = None
            else:
                try:
                    v = int(b[k])
                except (TypeError, ValueError):
                    raise ValueError(f'{k} must be a whole number') from None
                if not lo <= v <= hi:
                    raise ValueError(f'{k} must be between {lo} and {hi}')
                f[k] = v
    if 'enabled' in b:
        f['enabled'] = bool(b['enabled'])
    for k in ('hours_from', 'hours_until'):
        if k in b:
            t = recurrence.parse_hhmm(b[k])
            f[k] = f'{t.hour:02d}:{t.minute:02d}'
    if 'level' in b:
        if b['level'] not in ('boot', 'network'):
            raise ValueError("level must be 'boot' or 'network'")
        f['level'] = b['level']
    if 'test_vlan' in b:
        if b['test_vlan'] in (None, ''):
            f['test_vlan'] = None
        else:
            v = int(b['test_vlan'])
            if not 0 <= v <= 4094:
                raise ValueError('the test VLAN must be between 0 and 4094')
            f['test_vlan'] = v
    if 'probe_address' in b:
        pa = str(b.get('probe_address') or '').strip() or None
        if pa:
            import ipaddress
            try:
                iface = ipaddress.IPv4Interface(pa)
            except ValueError:
                raise ValueError('the probe address must be an IPv4 address with its prefix, e.g. 172.16.0.250/25') from None
            if iface.network.prefixlen == 32 or '/' not in pa:
                raise ValueError("the probe address needs the test subnet's prefix, e.g. /24")
        f['probe_address'] = pa
    if 'default_ports' in b:
        f['default_ports'] = _ports(b['default_ports'])
    return f


def _ports(v) -> list:
    items = v if isinstance(v, list) else [x for x in str(v or '').replace(';', ',').replace(' ', ',').split(',') if x]
    out = []
    for x in items:
        try:
            p = int(x)
        except (TypeError, ValueError):
            raise ValueError(f'{x!r} is not a port number') from None
        if not 1 <= p <= 65535:
            raise ValueError(f'{p} is not a port number (1-65535)')
        if p not in out:
            out.append(p)
    return out[:20]


def _check_network_plan(plan: dict) -> None:
    if plan.get('level') == 'network' and (plan.get('test_vlan') is None or not plan.get('probe_address')):
        raise ValueError('a network test needs a test VLAN and the proxy\'s probe address on it')


def _test_plan_in_scope(pid: int):
    folder, err = _scope()
    if err:
        return None, err
    plan = db.get_test_plan(pid)
    if not plan or plan['folder_id'] != folder:
        return None, _err('test plan not found', 404)
    return plan, None


@app.get('/api/v1/test-plans')
@_require_token
def test_plans_list():
    """The folder's test plans with their members, where tests run, which proxies can run network checks,
    and the backed-up VMs to pick from."""
    folder, err = _scope()
    if err:
        return err
    import testrestore
    clusters = db.folder_clusters(folder)
    proxies = []
    for c in clusters:
        for p in db.get_proxies(c['cluster_id'], enabled_only=True):
            caps = p.get('capabilities') or {}
            proxies.append({'id': p['id'], 'name': p.get('name'), 'cluster_id': c['cluster_id'], 'cluster_name': c['cluster_name'],
                            'role': c['role'], 'version': p.get('version'),
                            'host_network': bool(caps.get('host_network')) and 'netcheck' in (caps.get('jobs') or [])})
    plans = []
    for pl in db.get_test_plans(folder):
        d = dict(pl, members=db.test_plan_vms(pl['id']))
        plans.append(d)
    return jsonify(_plain({'folder_id': folder, 'folder_name': db.folder_name(folder) if folder else None,
                           'clusters': clusters, 'proxies': proxies, 'plans': plans, 'vms': db.backed_up_vms(folder),
                           'running': list(testrestore.running().values())}))


@app.post('/api/v1/test-plans')
@_require_token
def test_plans_create():
    folder, err = _scope()
    if err:
        return err
    if _target_is_nfs(_cluster_arg()):
        return _err(jobs.smb_only_error('A test restore'))
    b = request.get_json(silent=True) or {}
    try:
        f = _test_plan_fields(b, True)
        _check_network_plan(f)
    except (ValueError, recurrence.RecurrenceError) as e:
        return _err(str(e))
    pid = db.add_test_plan(folder, (str(b.get('updated_by') or '').strip() or None), **f)
    return jsonify({'ok': True, 'id': pid}), 201


@app.put('/api/v1/test-plans/<int:pid>')
@_require_token
def test_plans_update(pid):
    plan, err = _test_plan_in_scope(pid)
    if err:
        return err
    b = request.get_json(silent=True) or {}
    try:
        f = _test_plan_fields(b, False)
        _check_network_plan(dict(plan, **f))
    except (ValueError, recurrence.RecurrenceError) as e:
        return _err(str(e))
    db.update_test_plan(pid, (str(b.get('updated_by') or '').strip() or None), **f)
    return jsonify({'ok': True})


@app.delete('/api/v1/test-plans/<int:pid>')
@_require_token
def test_plans_delete(pid):
    plan, err = _test_plan_in_scope(pid)
    if err:
        return err
    db.delete_test_plan(pid)
    return jsonify({'ok': True})


@app.post('/api/v1/test-plans/<int:pid>/run')
@_require_token
def test_plans_run(pid):
    """Queue a round now (it runs when the target may take it, like a scheduled one)."""
    plan, err = _test_plan_in_scope(pid)
    if err:
        return err
    if _target_is_nfs(_cluster_arg()):
        return _err(jobs.smb_only_error('A test restore'))
    import testrestore
    n = testrestore.queue_round(plan, datetime.now(timezone.utc))
    return jsonify({'ok': True, 'queued': n})


@app.post('/api/v1/test-plans/<int:pid>/vms')
@_require_token
def test_plans_vm_set(pid):
    """{cluster_id, vm_uuid, vm_name, mode: fixed | exclude, ports?}"""
    plan, err = _test_plan_in_scope(pid)
    if err:
        return err
    b = request.get_json(silent=True) or {}
    cid, vm = str(b.get('cluster_id') or ''), str(b.get('vm_uuid') or '').strip()
    if not cluster_registry.is_uuid(cid) or not vm:
        return _err('cluster_id and vm_uuid required')
    known, folder = db.folder_of_cluster(cid)
    if not known or folder != plan['folder_id']:
        return _err('that VM is not in this folder')
    mode = b.get('mode') or 'fixed'
    if mode not in ('fixed', 'exclude'):
        return _err("mode must be 'fixed' or 'exclude'")
    try:
        ports = None if b.get('ports') in (None, '') else _ports(b['ports'])
    except ValueError as e:
        return _err(str(e))
    db.set_test_plan_vm(pid, cid, vm, (str(b.get('vm_name') or '').strip() or None), mode, ports)
    return jsonify({'ok': True})


@app.delete('/api/v1/test-plans/<int:pid>/vms')
@_require_token
def test_plans_vm_remove(pid):
    plan, err = _test_plan_in_scope(pid)
    if err:
        return err
    b = request.get_json(silent=True) or {}
    cid = str(b.get('cluster_id') or request.args.get('cluster_id') or '')
    vm = str(b.get('vm_uuid') or request.args.get('vm_uuid') or '')
    if not cluster_registry.is_uuid(cid) or not vm:
        return _err('cluster_id and vm_uuid required')
    return jsonify({'ok': True, 'removed': db.remove_test_plan_vm(pid, cid, vm)})


@app.get('/api/v1/test-runs')
@_require_token
def test_runs_list():
    limit = max(1, min(request.args.get('limit', 100, type=int), 500))
    try:
        rows = db.test_runs(_clusters_arg(), limit)
    except Exception:                                   # noqa: BLE001 — before migration 053
        rows = []
    return jsonify([_ser(r) for r in rows])


@app.get('/api/v1/test-runs/<int:run_id>/screenshot')
@_require_token
def test_run_screenshot(run_id):
    from flask import Response
    data = db.test_run_screenshot(run_id)
    if data is None:
        return _err('no screenshot', 404)
    return Response(data, mimetype='image/png')


# ----------------------------------------------------------- planned verification
def _verify_fields(b: dict) -> dict:
    f = {}
    if 'interval_days' in b:
        try:
            n = int(b['interval_days'])
        except (TypeError, ValueError):
            raise ValueError('the interval must be a whole number of days') from None
        if not 0 <= n <= 90:
            raise ValueError('the interval must be between 0 (off) and 90 days')
        f['interval_days'] = n
    for k in ('hours_from', 'hours_until'):
        if k in b:
            t = recurrence.parse_hhmm(b[k])
            f[k] = f'{t.hour:02d}:{t.minute:02d}'
    if 'dr_during_backups' in b:
        f['dr_during_backups'] = bool(b['dr_during_backups'])
    return f


@app.get('/api/v1/verification')
@_require_token
def verification_get():
    """The selected cluster's folder: verification settings, counts, the proxies that take part."""
    folder, err = _scope()
    if err:
        return err
    out = verifier.status(folder)
    out['folder_id'] = folder
    out['folder_name'] = db.folder_name(folder) if folder else None
    return jsonify(_plain(out))


@app.put('/api/v1/verification')
@_require_token
def verification_put():
    folder, err = _scope()
    if err:
        return err
    b = request.get_json(silent=True) or {}
    try:
        f = _verify_fields(b)
    except (ValueError, recurrence.RecurrenceError) as e:
        return _err(str(e))
    db.save_verify_settings(folder, (str(b.get('updated_by') or '').strip() or None), **f)
    return verification_get()


# ----------------------------------------------------------- vulnerability scan (phase 2: inventories)
def _scan_fields(b: dict) -> dict:
    f = {}
    if 'enabled' in b:
        f['enabled'] = bool(b['enabled'])
    for k, lo, hi, what in (('max_age_days', 0, 90, 'the maximum age must be between 0 (no scan snapshots) and 90 days'),
                            ('time_limit_seconds', 60, 900, 'the time limit must be between 60 and 900 seconds')):
        if k in b:
            try:
                n = int(b[k])
            except (TypeError, ValueError):
                raise ValueError(what) from None
            if not lo <= n <= hi:
                raise ValueError(what)
            f[k] = n
    for k in ('hours_from', 'hours_until'):
        if k in b:
            t = recurrence.parse_hhmm(b[k])
            f[k] = f'{t.hour:02d}:{t.minute:02d}'
    return f


@app.get('/api/v1/vulnscan')
@_require_token
def vulnscan_get():
    """The selected cluster's folder: scan settings (off by default)."""
    folder, err = _scope()
    if err:
        return err
    return jsonify(_plain(dict(db.scan_settings(folder), folder_id=folder, folder_name=db.folder_name(folder) if folder else None)))


@app.put('/api/v1/vulnscan')
@_require_token
def vulnscan_put():
    folder, err = _scope()
    if err:
        return err
    b = request.get_json(silent=True) or {}
    try:
        f = _scan_fields(b)
    except (ValueError, recurrence.RecurrenceError) as e:
        return _err(str(e))
    db.save_scan_settings(folder, (str(b.get('updated_by') or '').strip() or None), **f)
    return vulnscan_get()


@app.get('/api/v1/vulnscan/scans')
@_require_token
def vulnscan_scans():
    cid = _cluster_arg()
    if not cid:
        return _err('cluster is required')
    vm = (request.args.get('vm') or '').strip() or None
    return jsonify([_plain(r) for r in db.scans_for(cid, vm, min(int(request.args.get('limit') or 50), 500))])


@app.get('/api/v1/vulnscan/inventories/<int:inv_id>')
@_require_token
def vulnscan_inventory(inv_id):
    inv = db.get_inventory(inv_id)
    return jsonify(_plain(inv)) if inv else _err('inventory not found', 404)


@app.post('/api/v1/vulnscan/scan')
@_require_token
def vulnscan_scan_now():
    """Read one VM's inventory from a scan snapshot now, outside the folder's hours (in the background).
    body: {cluster_id, vm_uuid}. 409 while the cluster's proxies are all busy."""
    b = request.get_json(silent=True) or {}
    cid, vm_uuid = str(b.get('cluster_id') or '').strip(), str(b.get('vm_uuid') or '').strip()
    if not cluster_registry.is_uuid(cid) or not cluster_registry.get(cid):
        return _err('unknown cluster')
    try:
        hc = jobs.client_for(cid)
        vm = hc.get_vm(vm_uuid)
    except HyperCoreError as e:
        return _err(str(e), 404 if 'not found' in str(e) else 502)
    if vulnscan.is_proxy_vm(vm):
        return _err('proxy VMs are not scanned (their image is covered by the release CVE check)')
    proxies = [p for p in db.get_proxies(cid, enabled_only=True) if p.get('vm_uuid') and vulnscan.proxy_can_scan(p)]
    if not proxies:
        return _err('no enabled proxy of version 0.7.0 or later on this cluster', 409)
    proxies.sort(key=lambda p: not vulnscan.proxy_has_keys(p))       # a proxy with a key store first (encrypted VMs)
    st = db.scan_settings_for_cluster(cid)
    for p in proxies:
        lock = incremental.proxy_lock(p['id'])
        if lock.acquire(blocking=False):
            break
    else:
        return _err('every proxy of this cluster is busy; try again later', 409)

    def run():
        try:
            vulnscan.scan_with_snapshot(cid, vm, incremental.ensure_reachable(db.get_proxy(p['id'], with_secret=True)),
                                        int(st['time_limit_seconds']), hc)
        except Exception:                               # noqa: BLE001
            log.exception('scan of %s failed', vm.get('name'))
        finally:
            lock.release()
    threading.Thread(target=run, name=f'vulnscan-{vm_uuid[:8]}', daemon=True).start()
    return jsonify({'ok': True, 'proxy': p['name']}), 202


# ------------------------------------------------------------------ unlock keys (write-only, on the proxy VMs)
# Keys for BitLocker / LUKS go to the key store of every proxy VM of the cluster (plans/PLAN-vuln-scan.md, Key
# store). Relayed, never stored or logged here; no route returns one. The audit names the key ID or VM only.
def _key_proxies(cid: str) -> tuple[list[dict], list[dict]]:
    """(proxies with a key store, the others with the reason) of a cluster."""
    have, other = [], []
    for p in db.get_proxies(cid, enabled_only=True):
        if vulnscan.proxy_has_keys(p):
            have.append(p)
        elif vulnscan._version(p.get('version')) >= vulnscan.KEYS_PROXY:
            other.append({'id': p['id'], 'name': p['name'], 'reason': 'builtin'})
        else:
            other.append({'id': p['id'], 'name': p['name'], 'reason': 'version', 'version': p.get('version')})
    return have, other


def _keys_call(p: dict, method: str, path: str, **kw):
    pc = incremental.proxy_client_for(incremental.ensure_reachable(db.get_proxy(p['id'], with_secret=True)))
    return pc._request(method, path, timeout=kw.pop('timeout', 60), **kw)


def _keys_cluster(b: dict | None = None):
    cid = str((b or {}).get('cluster_id') or _cluster_arg() or '').strip()
    return cid if cluster_registry.is_uuid(cid) and cluster_registry.get(cid) else None


@app.get('/api/v1/vulnscan/keys')
@_require_token
def vulnscan_keys():
    """What the cluster's key stores hold, one row per key (key ID or VM), with the proxies that hold it and those
    that miss it. Never a key."""
    cid = _keys_cluster()
    if not cid:
        return _err('unknown cluster')
    have, other = _key_proxies(cid)
    try:
        names = {v['uuid']: v.get('name') for v in jobs.client_for(cid).list_vms()}
    except HyperCoreError:
        names = {}
    rows, proxies = {}, []
    for p in have:
        entry = {'id': p['id'], 'name': p['name'], 'keystore': True}
        try:
            for k in _keys_call(p, 'GET', '/keys') or []:
                ref = (k['kind'], k.get('key_id') or k.get('vm'), '' if k['kind'] == 'bitlocker' else k.get('hint'))
                row = rows.setdefault(ref, {'kind': k['kind'], 'key_id': k.get('key_id'), 'vm': k.get('vm'),
                                            'vm_name': names.get(k.get('vm')), 'hint': k.get('hint'),
                                            'comment': k.get('comment'), 'added': k.get('added'),
                                            'last_used': k.get('last_used'), 'held_by': []})
                row['held_by'].append({'proxy_id': p['id'], 'id': k['id']})
                row['last_used'] = max(filter(None, [row['last_used'], k.get('last_used')]), default=None)
        except ProxyError as e:
            entry['error'] = str(e)
        proxies.append(entry)
    reachable = {p['id'] for p in proxies if not p.get('error')}
    for row in rows.values():
        row['missing_on'] = sorted(p['name'] for p in have if p['id'] in reachable
                                   and p['id'] not in {h['proxy_id'] for h in row['held_by']})
    keys = sorted(rows.values(), key=lambda r: (r['kind'], (r.get('vm_name') or r.get('key_id') or '').lower()))
    return jsonify({'proxies': proxies + [dict(o, keystore=False) for o in other], 'keys': keys})


@app.post('/api/v1/vulnscan/keys')
@_require_token
def vulnscan_keys_add():
    """body: {cluster_id, kind: bitlocker|luks, key_id (BitLocker) | vm_uuid (LUKS), secret, comment}. Sent to every
    proxy with a key store of the cluster; the answer says per proxy what happened."""
    b = request.get_json(silent=True) or {}
    cid = _keys_cluster(b)
    if not cid:
        return _err('unknown cluster')
    have, _ = _key_proxies(cid)
    if not have:
        return _err('this cluster has no proxy VM with a key store (proxy 0.8.0 or later, not the built-in proxy)', 409)
    item = {'kind': b.get('kind'), 'key_id': b.get('key_id'), 'vm': b.get('vm_uuid'), 'secret': b.get('secret'),
            'comment': b.get('comment')}
    results, ok = [], 0
    for p in have:
        try:
            r = _keys_call(p, 'POST', '/keys', json=item) or {}
            results.append({'proxy': p['name'], 'result': r.get('result')})
            ok += 1
        except ProxyError as e:
            if e.payload and e.payload.get('error') and str(e).startswith('proxy returned 400'):
                return _err(e.payload['error'])                # invalid key: the same on every proxy
            results.append({'proxy': p['name'], 'error': str(e)})
    item.pop('secret', None)
    db.audit('vuln.key.add', b.get('updated_by') or 'unknown',
             {'kind': item['kind'], 'key_id': item['key_id'], 'vm': item['vm'], 'proxies': results}, cid,
             target=f"vuln-key:{item['key_id'] or item['vm']}")
    return jsonify({'ok': ok == len(have), 'results': results}), 200 if ok else 502


@app.post('/api/v1/vulnscan/keys/delete')
@_require_token
def vulnscan_keys_delete():
    """body: {cluster_id, entries: [{proxy_id, id}], key_id | vm (for the audit)}."""
    b = request.get_json(silent=True) or {}
    cid = _keys_cluster(b)
    if not cid:
        return _err('unknown cluster')
    have = {p['id']: p for p in _key_proxies(cid)[0]}
    entries = b.get('entries')
    if not isinstance(entries, list) or not entries:
        return _err('entries is required')
    results = []
    for e in entries:
        p = have.get(e.get('proxy_id') if isinstance(e, dict) else None)
        if p is None or not re.fullmatch(r'[0-9a-f]{32}', str(e.get('id') or '')):
            return _err('an entry names a proxy of another cluster or no key')
        try:
            _keys_call(p, 'DELETE', f"/keys/{e['id']}")
            results.append({'proxy': p['name'], 'result': 'deleted'})
        except ProxyError as x:
            results.append({'proxy': p['name'], 'error': str(x)})
    db.audit('vuln.key.delete', b.get('updated_by') or 'unknown',
             {'key_id': b.get('key_id'), 'vm': b.get('vm'), 'proxies': results}, cid,
             target=f"vuln-key:{b.get('key_id') or b.get('vm') or '?'}")
    return jsonify({'ok': all('error' not in r for r in results), 'results': results})


@app.post('/api/v1/vulnscan/keys/import')
@_require_token
def vulnscan_keys_import():
    """body: {cluster_id, csv, dry_run}. The CSV goes to every proxy with a key store; LUKS lines may name the VM
    (unique names of the cluster are sent along). Answer: the first proxy's per-line report plus counts per proxy."""
    b = request.get_json(silent=True) or {}
    cid = _keys_cluster(b)
    if not cid:
        return _err('unknown cluster')
    if not isinstance(b.get('csv'), str) or not b['csv'].strip():
        return _err('csv is required')
    have, _ = _key_proxies(cid)
    if not have:
        return _err('this cluster has no proxy VM with a key store (proxy 0.8.0 or later, not the built-in proxy)', 409)
    try:
        vms = jobs.client_for(cid).list_vms()
    except HyperCoreError as e:
        return _err(str(e), 502)
    count = {}
    for v in vms:
        count[(v.get('name') or '').lower()] = count.get((v.get('name') or '').lower(), 0) + 1
    names = {v['name']: v['uuid'] for v in vms if v.get('name') and count[v['name'].lower()] == 1}
    dry = b.get('dry_run', True) is not False
    report, per_proxy = None, []
    for p in have:
        try:
            r = _keys_call(p, 'POST', '/keys/import', json={'csv': b['csv'], 'dry_run': dry, 'vm_names': names}, timeout=120)
            report = report or r
            per_proxy.append({'proxy': p['name'], 'counts': r.get('counts')})
        except ProxyError as e:
            if e.payload and str(e).startswith('proxy returned 400'):
                return _err(e.payload.get('error') or str(e))
            per_proxy.append({'proxy': p['name'], 'error': str(e)})
        if dry:
            break                                            # a dry run's report is the same on every proxy
    if not dry:
        db.audit('vuln.key.import', b.get('updated_by') or 'unknown', {'proxies': per_proxy}, cid, target='vuln-keys:csv')
    return jsonify({'dry_run': dry, 'report': report, 'proxies': per_proxy}), 200 if report else 502


VULN_REASONS = ('vendor', 'mitigated', 'accepted', 'false_positive')
MUTE_DAYS_DEFAULT, MUTE_DAYS_MAX = 90, 365
_CVE_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9.:_-]{2,63}$')


@app.get('/api/v1/vulnscan/overview')
@_require_token
def vulnscan_overview():
    """Per VM of the clusters asked for: open findings by severity (muted apart), end of life, apps; plus every
    VM's newest scan (for 'not scanned, with the reason') and whether the scanner runs."""
    cids = _clusters_arg()
    if not cids:
        return _err('cluster is required')
    cids = cids if isinstance(cids, list) else [cids]
    st = vulnmatch.status()
    unchecked = vulnmatch.unchecked_recent() if st is not None else None
    return jsonify(_plain({'vms': db.vm_counts(cids), 'scans': db.scan_health(cids), 'unchecked': unchecked,
                           'scanner': {'running': st is not None, 'missing': (st or {}).get('missing'),
                                       'refreshing': (st or {}).get('refreshing')}}))


@app.get('/api/v1/vulnscan/vm')
@_require_token
def vulnscan_vm():
    cid, vm = _cluster_arg(), (request.args.get('vm') or '').strip()
    if not cid or not vm:
        return _err('cluster and vm are required')
    out = db.vm_findings(cid, vm, include_fixed=request.args.get('fixed') in ('1', 'true'))
    out['notes'] = db.notes_for(cid, vm)
    out['scans'] = db.scans_for(cid, vm, 10)
    return jsonify(_plain(out))


@app.get('/api/v1/vulnscan/sources')
@_require_token
def vulnscan_sources():
    st = vulnmatch.status()
    return jsonify(_plain(st)) if st is not None else jsonify({'running': False})


@app.post('/api/v1/vulnscan/sources/refresh')
@_require_token
def vulnscan_sources_refresh():
    try:
        return jsonify(vulnmatch.refresh()), 202
    except vulnmatch.ScannerError as e:
        return _err(str(e), 409 if 'answered 409' in str(e) else 503)


@app.post('/api/v1/vulnscan/match')
@_require_token
def vulnscan_match_now():
    vulnmatch.kick()
    return jsonify({'ok': True}), 202


def _author(b: dict) -> tuple[str, str, str | None]:
    who = str(b.get('author') or b.get('created_by') or '').strip()
    rank = str(b.get('author_rank') or '').strip()
    node = str(b.get('author_node') or '').strip() or None
    if not who or rank not in ('root', 'node', 'cluster', 'vm') or (rank == 'node') != bool(node):
        raise ValueError('author, author_rank and author_node are set by the dashboard')
    if node and not cluster_registry.is_uuid(node):
        raise ValueError('author_node must be a node id')
    return who, rank, node


@app.post('/api/v1/vulnscan/decisions')
@_require_token
def vulnscan_decide():
    """Acknowledge or mute a finding. body: {kind: ack|mute, cluster_id, vm_uuid (the VM it was decided from),
    cve, product, scope: vm|tag|cluster|folder, tag (scope tag: one of the VM's tags), reason (mute),
    expires_days (mute, 1..365, default 90), checks (mute, reason mitigated, scope vm: mitigations.normalize),
    due_date (ack), created_by / author_rank / author_node (the dashboard's)}."""
    b = request.get_json(silent=True) or {}
    kind, scope = b.get('kind'), b.get('scope') or 'vm'
    cid, vm = str(b.get('cluster_id') or '').strip(), str(b.get('vm_uuid') or '').strip()
    cve, product = str(b.get('cve') or '').strip(), str(b.get('product') or '').strip()
    if kind not in ('ack', 'mute') or scope not in ('vm', 'tag', 'cluster', 'folder'):
        return _err('kind must be ack or mute, scope vm, tag, cluster or folder')
    if kind == 'ack' and scope != 'vm':
        return _err('an acknowledgement is for one VM')
    if not cluster_registry.is_uuid(cid) or not vm or not _CVE_RE.match(cve) or not product or len(product) > 200:
        return _err('cluster_id, vm_uuid, cve and product are required')
    try:
        who, rank, node = _author(b)
    except ValueError as e:
        return _err(str(e))
    f = db.finding_exists(cid, vm, cve, product)
    if not f:
        return _err('no such finding on this VM', 404)
    d = {'kind': kind, 'cluster_id': cid, 'scope': scope, 'cve': cve, 'product': product, 'created_by': who,
         'author_rank': rank, 'author_node': node, 'severity_at': f['severity'], 'kev_at': bool(f['kev'] or f['exploited'])}
    if scope == 'vm':
        d['vm_uuid'] = vm
    if scope == 'tag':
        tag = str(b.get('tag') or '').strip()
        if not tag or tag not in db.vm_status_tags(cid, vm):
            return _err("tag: one of this VM's HyperCore tags (as read at its last scan)")
        d['tag'] = tag
    if scope == 'folder':
        known, folder = db.folder_of_cluster(cid)
        if not folder:
            return _err('this cluster is in no folder')
        d['folder_id'] = folder
    if kind == 'mute':
        if b.get('reason') not in VULN_REASONS:
            return _err('reason: one of ' + ', '.join(VULN_REASONS))
        try:
            days = int(MUTE_DAYS_DEFAULT if b.get('expires_days') in (None, '') else b['expires_days'])
        except (TypeError, ValueError):
            return _err('expires_days must be a number')
        if not 1 <= days <= MUTE_DAYS_MAX:
            return _err(f'a mute ends after 1 to {MUTE_DAYS_MAX} days')
        d['reason'] = b['reason']
        d['expires_at'] = datetime.now(timezone.utc) + timedelta(days=days)
        if b.get('checks'):
            if b['reason'] != 'mitigated' or scope != 'vm':
                return _err('mitigation checks go with reason "mitigated", on one VM')
            try:
                d['checks'] = mitigations.normalize(b['checks'])
            except ValueError as e:
                return _err(str(e))
    elif b.get('due_date'):
        try:
            d['due_date'] = date.fromisoformat(str(b['due_date']))
        except ValueError:
            return _err('due_date: YYYY-MM-DD')
    return jsonify(_plain(db.add_decision(d))), 201


@app.post('/api/v1/vulnscan/decisions/<int:decision_id>/end')
@_require_token
def vulnscan_end_decision(decision_id):
    b = request.get_json(silent=True) or {}
    who = str(b.get('by') or '').strip()
    if not who:
        return _err('by is required')
    return jsonify({'ok': True}) if db.end_decision(decision_id, who) else _err('not found or already ended', 404)


@app.post('/api/v1/vulnscan/notes')
@_require_token
def vulnscan_add_note():
    b = request.get_json(silent=True) or {}
    cid, vm = str(b.get('cluster_id') or '').strip(), str(b.get('vm_uuid') or '').strip()
    cve, product, text = str(b.get('cve') or '').strip(), str(b.get('product') or '').strip(), str(b.get('text') or '').strip()
    if not cluster_registry.is_uuid(cid) or not vm or not _CVE_RE.match(cve) or not product:
        return _err('cluster_id, vm_uuid, cve and product are required')
    if not 1 <= len(text) <= 4000:
        return _err('a note is 1 to 4000 characters')
    try:
        who, rank, node = _author(b)
    except ValueError as e:
        return _err(str(e))
    if not db.finding_exists(cid, vm, cve, product):
        return _err('no such finding on this VM', 404)
    return jsonify(_plain(db.add_note({'cluster_id': cid, 'vm_uuid': vm, 'cve': cve, 'product': product, 'text': text,
                                       'author': who, 'author_rank': rank, 'author_node': node}))), 201


@app.put('/api/v1/vulnscan/notes/<int:note_id>')
@_require_token
def vulnscan_edit_note(note_id):
    b = request.get_json(silent=True) or {}
    text, who = str(b.get('text') or '').strip(), str(b.get('author') or '').strip()
    if not who or not 1 <= len(text) <= 4000:
        return _err('author and a text of 1 to 4000 characters are required')
    return jsonify({'ok': True}) if db.update_note(note_id, who, text) else _err('not found, or not yours', 404)


@app.delete('/api/v1/vulnscan/notes/<int:note_id>')
@_require_token
def vulnscan_delete_note(note_id):
    who = (request.args.get('author') or '').strip()
    if not who:
        return _err('author is required')
    return jsonify({'ok': True}) if db.update_note(note_id, who, None) else _err('not found, or not yours', 404)


@app.get('/api/v1/chains/<int:chain_id>/points')
@_require_token
def chain_points(chain_id):
    ch = db.get_chain(chain_id)
    if not ch:
        return _err('chain not found', 404)
    return jsonify([dict(_ser(p), short_disks=incremental.short_disks(p)) for p in db.get_points(chain_id)])


@app.delete('/api/v1/chains/<int:chain_id>')
@_require_token
def chain_delete(chain_id):
    """Delete a chain's data on the target (explicit action; retiring a plan never does this)."""
    ch = db.get_chain(chain_id)
    if not ch:
        return _err('chain not found', 404)
    work = db.chain_work(chain_id)
    if work['runs'] or (ch.get('status') == 'active' and db.plan_run_active(ch.get('plan_id'))):
        return _err('a backup of this chain is running; delete it when the run has finished', 409)
    if work['restores']:
        return _err('a restore from this chain is running; delete it when the restore has finished', 409)
    if any(m.get('chain_id') == chain_id for m in flr.list_mounts()):
        return _err('a point of this chain is open for file recovery; close it first', 409)
    if (incremental.verify_status(chain_id) or {}).get('state') == 'running':
        return _err('this chain is being verified; delete it when the verification has finished', 409)
    share = db.get_share(ch['target_id'], with_secret=True) if ch.get('target_id') else None
    if share:
        try:
            proxy = incremental.pick_proxy(ch['cluster_id'])
            pc = incremental.proxy_client_for(proxy)
            pc.wait(pc.submit('delete_chain', {'target': {'uri': share['uri_base'], 'username': share.get('username'),
                                                           'password': share.get('password')}, 'chain_dir': ch['chain_dir']}), timeout=3600)
        except (incremental.IncrementalError, ProxyError) as e:
            return _err(f'could not remove the chain on the target: {e}', 502)
    for p in db.get_points(chain_id):
        db.update_point(p['id'], status='pruned')
    db.update_chain(chain_id, status='deleted')
    incremental.release_anchor(ch)
    return jsonify({'ok': True})


def _verify_view(chain_id, entry):
    out = {'chain_id': chain_id, 'state': entry['state'], 'progress': entry.get('progress') or {}, 'error': entry.get('error'),
           'started_at': entry.get('started_at')}
    if entry.get('result') is not None:
        r = entry['result']
        out['ok'] = r.get('ok'); out['failed'] = r.get('failed') or {}; out['bytes'] = r.get('bytes'); out['duration_s'] = r.get('duration_s')
        # points whose checksums a proxy from 0.6.5 on re-took once: written by a prune of an older proxy
        out['healed'] = r.get('healed') or []
    return out


@app.post('/api/v1/chains/<int:chain_id>/verify')
@_require_token
def chain_verify(chain_id):
    """Start a background re-hash of every point of the chain; GET the same path follows it.
    A chain of several tens of GB takes longer than one HTTP request."""
    if not db.get_chain(chain_id):
        return _err('chain not found', 404)
    try:
        entry = incremental.start_verify(chain_id)
    except (incremental.IncrementalError, ProxyError) as e:
        return _err(str(e), 502)
    return jsonify(_verify_view(chain_id, entry)), 202


@app.get('/api/v1/chains/<int:chain_id>/verify')
@_require_token
def chain_verify_status(chain_id):
    entry = incremental.verify_status(chain_id)
    if entry is None:
        return jsonify({'chain_id': chain_id, 'state': 'idle'})
    return jsonify(_verify_view(chain_id, entry))


# ----------------------------------------------------------------- restores
@app.get('/api/v1/restores')
@_require_token
def restores_list():
    limit = max(1, min(request.args.get('limit', 50, type=int), 500))
    return jsonify([_ser(r) for r in db.get_restores(_clusters_arg(), limit)])


@app.post('/api/v1/restores')
@_require_token
def restores_start():
    """Restore a point as a new VM, on its own cluster or on another cluster of the same folder (the folder's
    share holds the chain; that cluster's proxy reads it). body: {point_id, target_name, target_cluster_id,
    mac_policy: original|new, nic_connected: bool, start: bool, verify: bool (default true: re-hash the chain first)}"""
    b = request.get_json(silent=True) or {}
    point = db.get_point(int(b.get('point_id') or 0)) if str(b.get('point_id') or '').isdigit() else None
    chain = db.get_chain(point['chain_id']) if point else None
    if not point or not chain or point.get('status') != 'ok':
        return _err('restore point not found')
    if chain['status'] == 'deleted':
        return _err('this chain was deleted')
    share = db.get_share(chain['target_id']) if chain.get('target_id') else None
    if share and jobs.is_nfs(share['uri_base']):
        return _err(jobs.smb_only_error('A VM restore'))
    policy = (b.get('mac_policy') or 'new')
    if policy == 'auto':                                   # former default; MAC addresses are kept on request only
        policy = 'new'
    if policy not in ('original', 'new'):
        return _err('mac_policy must be new or original')
    name = str(b.get('target_name') or f"{chain['vm_name']}-restored").strip()
    target_cid = str(b.get('target_cluster_id') or chain['cluster_id']).strip()
    if not cluster_registry.is_uuid(target_cid):
        return _err('target_cluster_id must be a cluster id')
    if target_cid != chain['cluster_id']:
        known, folder = db.folder_of_cluster(target_cid)
        same = known and folder is not None and folder == db.folder_of_cluster(chain['cluster_id'])[1]
        if not same:
            return _err('a point restores to a cluster of its own folder only')
        tc = cluster_registry.get(target_cid)
        if not tc or not tc.enabled:
            return _err('the target cluster is not enabled')
        if not any(p.get('vm_uuid') for p in db.get_proxies(target_cid, enabled_only=True)):
            return _err('the target cluster has no backup proxy: deploy one there first')
    try:
        existing = {(v['name'] or '').lower() for v in jobs.client_for(target_cid).list_vms()}
    except HyperCoreError as e:
        return _err(f'could not verify VM names on the cluster ({e}); restore not started', 502)
    if name.lower() in existing:
        return _err(f"a VM named '{name}' already exists on the cluster; choose another name", 409)
    params = {'mac_policy': policy, 'nic_connected': bool(b.get('nic_connected', False)), 'start': bool(b.get('start', False)),
              'verify': bool(b.get('verify', True))}
    rid = db.add_restore(point, chain, name, params, b.get('requested_by'), cluster_id=target_cid)
    scheduler.run_restore(rid)
    return jsonify({'ok': True, 'id': rid}), 201


# ------------------------------------------------------- file-level recovery
@app.get('/api/v1/flr/mounts')
@_require_token
def flr_mounts():
    return jsonify(flr.list_mounts(_clusters_arg()))


@app.post('/api/v1/flr/mounts')
@_require_token
def flr_mount():
    b = request.get_json(silent=True) or {}
    keys = b.get('keys') or []
    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
        return _err('keys must be a list of strings')
    try:
        return jsonify(flr.mount_point(int(b.get('point_id') or 0), b.get('requested_by'), keys=keys)), 201
    except ProxyError as e:
        if e.payload.get('locked'):
            # only encrypted volumes and no key that opens them: the dashboard asks for one
            return jsonify({'error': e.payload.get('error') or str(e), 'locked': e.payload['locked']}), 422
        return _err(str(e), 502)
    except (incremental.IncrementalError, ValueError) as e:
        return _err(str(e), 502)


def _flr_status(e: Exception) -> int:
    """A path or mount the proxy does not know is a 404 for the caller too, not a proxy failure (502)."""
    text = str(e)
    return 404 if 'not found' in text or 'proxy returned 404' in text else 502


@app.get('/api/v1/flr/mounts/<mid>/ls')
@_require_token
def flr_ls(mid):
    try:
        return jsonify(flr.ls(mid, request.args.get('path') or '/'))
    except (incremental.IncrementalError, ProxyError) as e:
        return _err(str(e), _flr_status(e))


@app.get('/api/v1/flr/mounts/<mid>/<kind>')
@_require_token
def flr_download(mid, kind):
    """Streams a file (kind=file, ?path=) or a zip (kind=zip, ?paths=a,b&name=) from the proxy."""
    if kind not in ('file', 'zip'):
        return _err('unknown download kind', 404)
    from flask import Response, stream_with_context
    try:
        r = flr.stream(mid, kind, dict(request.args))
    except (incremental.IncrementalError, ProxyError) as e:
        msg = 'file not found in the restore point' if str(e) == 'proxy returned 404' else str(e)
        return _err(msg, _flr_status(e))
    headers = {k: v for k, v in r.headers.items() if k.lower() in ('content-length', 'content-disposition', 'content-type')}
    return Response(stream_with_context(r.iter_content(1 << 20)), status=r.status_code, headers=headers)


@app.post('/api/v1/flr/mounts/<mid>/iso')
@_require_token
def flr_iso(mid):
    """Deliver the selected files as an ISO inserted into a VM's CD-ROM. body: {paths:[...], vm_uuid}"""
    b = request.get_json(silent=True) or {}
    try:
        rid = flr.start_iso_delivery(mid, [p for p in (b.get('paths') or []) if p], str(b.get('vm_uuid') or '').strip(), b.get('requested_by'))
    except (incremental.IncrementalError, ProxyError, HyperCoreError) as e:
        return _err(str(e), 502)
    scheduler.run_iso_delivery(rid)
    return jsonify({'ok': True, 'id': rid}), 201


@app.post('/api/v1/flr/iso/<int:rid>/eject')
@_require_token
def flr_eject(rid):
    try:
        return jsonify({'ok': True, 'iso': flr.eject_iso(rid)})
    except (incremental.IncrementalError, HyperCoreError) as e:
        return _err(str(e), 502)


@app.delete('/api/v1/flr/mounts/<mid>')
@_require_token
def flr_unmount(mid):
    flr.unmount(mid)
    return jsonify({'ok': True})


# ---------------------------------------------------------- proxy deployment
@app.get('/api/v1/proxies/deployments')
@_require_token
def deployments_list():
    return jsonify([_ser(d) for d in db.get_deployments(None if request.args.get('all') else _cluster_arg())])


@app.delete('/api/v1/proxies/deployments')
@_require_token
def deployments_clear():
    """Remove the finished rows of the deployment log (all clusters with ?all=1, else the selected one)."""
    n = db.delete_finished_deployments(None if request.args.get('all') else _cluster_arg())
    return jsonify({'ok': True, 'removed': n})


@app.post('/api/v1/proxies/deploy')
@_require_token
def deployments_start():
    """Create a proxy VM on a cluster from a cloud image. body: {cluster_id, name, vcpu, mem_gb, disk_gb, vlan,
    ip:{mode, address, prefix, gateway, dns}, image_url, image_name, authorized_key, tz, test_vlan?}"""
    import deploy
    b = request.get_json(silent=True) or {}
    cid = str(b.get('cluster_id') or '').strip()
    if not cluster_registry.is_uuid(cid) or not cluster_registry.get(cid):
        return _err('unknown cluster')
    name = str(b.get('name') or '').strip()
    if not name or not jobs.safe_name(name) == name:
        return _err('name is required and may only contain letters, digits, dots, dashes and underscores')
    ip = b.get('ip') or {}
    if ip.get('mode') == 'static' and not ip.get('address'):
        return _err('a static address needs ip.address')
    try:
        params = {'name': name, 'vcpu': max(1, int(b.get('vcpu') or 2)), 'mem_gb': max(1, int(b.get('mem_gb') or 2)),
                  'disk_gb': max(10, int(b.get('disk_gb') or 20)), 'vlan': int(b.get('vlan') or 0), 'ip': ip,
                  'image_url': str(b.get('image_url') or deploy.DEFAULT_IMAGE_URL).strip(), 'image_name': str(b.get('image_name') or deploy.DEFAULT_IMAGE_NAME).strip(),
                  'authorized_key': str(b.get('authorized_key') or '').strip(), 'tz': (b.get('tz') or os.environ.get('TZ') or 'UTC'),
                  'test_vlan': None if b.get('test_vlan') in (None, '') else int(b['test_vlan'])}
    except (TypeError, ValueError):
        return _err('sizes and vlan must be numbers')
    if params['test_vlan'] is not None and not 0 <= params['test_vlan'] <= 4094:
        return _err('the test VLAN must be between 0 and 4094')
    if params['test_vlan'] is not None and params['test_vlan'] == params['vlan']:
        return _err('the test VLAN must differ from the proxy\'s own VLAN')
    info = proxy_image.stack_image(max_age=0)
    if not info.get('available'):
        return _err(f"this installation has no proxy image to push: {info.get('detail') or 'the dashboard did not report one'}", 502)
    if info.get('arch') not in (None, 'amd64'):
        return _err(f"this installation's proxy image is built for {info['arch']}; a HyperCore VM needs amd64. "
                    'Build the stack on an x86_64 host, or build the proxy image with --platform linux/amd64')
    did = db.add_deployment(cid, name, params, b.get('requested_by'))
    scheduler.run_deployment(did)
    return jsonify({'ok': True, 'id': did}), 201


def start(cfg: cfg_module.Config) -> None:
    app.config['API_TOKEN'] = cfg.api_token
    threading.Thread(target=lambda: app.run(host='0.0.0.0', port=cfg.api_port, debug=False, use_reloader=False),
                     name='backup-api', daemon=True).start()
    log.info('Backup REST API started', extra={'port': cfg.api_port})
