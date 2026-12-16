"""backup/incremental.py, proxy_client.py and the HyperCore client additions — pure logic with fakes."""
import importlib
import os
import re
import sys
import types
from datetime import datetime, timedelta, timezone

import pytest

_BACKUP = os.path.join(os.path.dirname(__file__), '..', 'backup')
_CLASH = ('config', 'db', 'log', 'api', 'hypercore', 'jobs', 'scheduler', 'incremental', 'vulnscan', 'vulnmatch', 'proxy_client', 'manifest_names')


def _import():
    saved = {n: sys.modules.pop(n) for n in _CLASH if n in sys.modules}
    sys.path.insert(0, _BACKUP)
    try:
        inc = importlib.import_module('incremental')
        pc = importlib.import_module('proxy_client')
        hc = importlib.import_module('hypercore')
        mn = importlib.import_module('manifest_names')
    finally:
        sys.path.remove(_BACKUP)
        for n in _CLASH:
            sys.modules.pop(n, None)
        sys.modules.update(saved)
    return inc, pc, hc, mn


inc, pcm, hcm, mn = _import()
NOW = datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc)


def _pt(seq, days_ago, chain_id=1):
    return {'id': 100 + seq, 'chain_id': chain_id, 'seq': seq, 'created_at': NOW - timedelta(days=days_ago)}


def test_plan_point_decisions():
    plan = {'full_every_n': 3}
    assert inc.plan_point(None, plan, None)[:3] == ('full', 0, None)
    chain = {'anchor_snapshot_uuid': 'a', 'runs_since_full': 1, 'next_seq': 2}
    assert inc.plan_point(chain, plan, {'seq': 1})[:3] == ('delta', 2, 1)
    kind, _, _, note = inc.plan_point(dict(chain, anchor_snapshot_uuid=None), plan, {'seq': 1})
    assert kind == 'full' and 'reference snapshot missing' in note
    kind, _, _, note = inc.plan_point(dict(chain, runs_since_full=3), plan, {'seq': 3})
    assert kind == 'full' and 'scheduled full' in note
    # a schedule's full rule replaces the count: its other days stay deltas, its full days are fulls
    assert inc.plan_point(dict(chain, runs_since_full=3), plan, {'seq': 3}, 'none')[0] == 'delta'
    assert inc.plan_point(dict(chain, runs_since_full=3), plan, {'seq': 3}, 'synthetic')[0] == 'delta'
    assert inc.plan_point(chain, plan, {'seq': 1}, 'real')[0] == 'full'
    kind, _, _, note = inc.plan_point(chain, dict(plan, force_full=True), {'seq': 1}, 'none')
    assert kind == 'full' and 'synthetic full' in note


def test_retention_by_count_and_age_never_drops_the_newest():
    pts = [_pt(0, 10), _pt(1, 9), _pt(2, 8), _pt(3, 1), _pt(4, 0)]
    assert [p['seq'] for p in inc.select_points_to_drop(pts, 3, None, NOW)] == [0, 1]
    assert [p['seq'] for p in inc.select_points_to_drop(pts, None, 5, NOW)] == [0, 1, 2]
    assert [p['seq'] for p in inc.select_points_to_drop(pts, 2, 5, NOW)] == [0, 1, 2]
    assert inc.select_points_to_drop([_pt(0, 40)], None, 30, NOW) == [], 'the only point is always kept'
    assert inc.select_points_to_drop(pts, 14, None, NOW) == []


def test_device_capacity_and_definition_subset():
    assert inc.device_capacity({'type': 'VIRTIO_DISK', 'capacity': 15000000000}) == 15000000000
    assert inc.device_capacity({'type': 'NVRAM', 'capacity': 540672}) == 1 << 20
    assert inc.device_capacity({'type': 'VTPM', 'capacity': 0}) == 1 << 20
    client = hcm.HyperCoreClient.__new__(hcm.HyperCoreClient)
    vm = {'uuid': 'u', 'name': 'exptest', 'mem': 4, 'numVCPU': 2, 'machineType': 'scale-uefi-tpm-9.5', 'operatingSystem': 'os_other',
          'cpuType': 'x', 'tags': 'a,b', 'bootDevices': ['d'], 'stats': [1, 2, 3], 'snapshotList': ['x'],
          'blockDevs': [{'uuid': 'c', 'type': 'IDE_CDROM', 'capacity': 0}, {'uuid': 'd', 'type': 'VIRTIO_DISK', 'capacity': 10, 'slot': 0},
                        {'uuid': 'n', 'type': 'NVRAM', 'capacity': 540672}, {'uuid': 't', 'type': 'VTPM', 'capacity': 0}],
          'netDevs': [{'uuid': 'nic', 'type': 'VIRTIO', 'macAddress': '02:00:5E:4B:5C:5E', 'vlan': 0, 'connected': True, 'ipv4Addresses': []}]}
    d = client.definition_of(vm)
    assert 'stats' not in d and d['netDevs'][0]['macAddress'] == '02:00:5E:4B:5C:5E' and 'ipv4Addresses' not in d['netDevs'][0]
    assert [b['uuid'] for b in client.backup_devices(vm)] == ['d', 'n', 't'], 'CD-ROM excluded, utility devices included'
    assert client.snapshot_serials({'deviceSnapshots': [{'uuid': 'd', 'serialNumber': 7}, {'uuid': 'n', 'serialNumber': 7}]}) == {'d': 7, 'n': 7}


def test_pinned_client_reports_a_restarting_proxy_as_unreachable(monkeypatch):
    """Docker's port forwarder accepts the connection before the container listens; the raw TLS EOF
    must surface as a ProxyError so probe loops retry instead of dying."""
    import ssl
    def eof(url, timeout=10):
        raise ssl.SSLEOFError('EOF occurred in violation of protocol')
    monkeypatch.setattr(pcm, 'certificate_fingerprint', eof)
    with pytest.raises(pcm.ProxyError, match='unreachable'):
        pcm.ProxyClient('https://10.0.0.5:8083', 't', tls_fingerprint='ab' * 32).identity()


def _clocked_client(monkeypatch, answers):
    """A ProxyClient whose job() polls play `answers` (dicts or ProxyErrors) on a fake clock (3 s per poll)."""
    clock = [0.0]
    monkeypatch.setattr(pcm.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(pcm.time, 'sleep', lambda s: clock.__setitem__(0, clock[0] + s))
    c = pcm.ProxyClient('http://px:8083', 't')
    c.cancelled = []
    seq = iter(answers)

    def job(jid):
        a = next(seq)
        if isinstance(a, Exception):
            clock[0] += 30                                  # a request that times out
            raise a
        return a
    c.job = job
    c.cancel = lambda jid: c.cancelled.append(jid)
    return c


def test_proxy_wait_rides_out_a_network_blip(monkeypatch):
    """One failed poll threw away a multi-hour full and left the job running on the proxy."""
    down = pcm.ProxyError('proxy unreachable at http://px:8083: timed out', kind='unreachable')
    c = _clocked_client(monkeypatch, [{'state': 'running'}, down, down, down, {'state': 'done', 'result': {'ok': 1}}])
    assert c.wait('j1')['result'] == {'ok': 1} and c.cancelled == []


def test_proxy_wait_gives_up_after_a_long_outage_and_cancels_the_job(monkeypatch):
    down = pcm.ProxyError('proxy unreachable at http://px:8083: refused', kind='unreachable')
    c = _clocked_client(monkeypatch, [{'state': 'running'}] + [down] * 50)
    with pytest.raises(pcm.ProxyError, match='job cancelled'):
        c.wait('j1')
    assert c.cancelled == ['j1']
    # any other refusal is not waited out
    c = _clocked_client(monkeypatch, [pcm.ProxyError('proxy returned 404: no such job')])
    with pytest.raises(pcm.ProxyError, match='404'):
        c.wait('j2')


def test_proxy_client_fingerprint_and_mac_match():
    assert pcm.normalise_fingerprint('AB:CD ef') == 'abcdef' and pcm.normalise_fingerprint(None) is None
    vms = [{'uuid': '1', 'name': 'a', 'netDevs': [{'macAddress': '02:00:5e:4b:5c:5e'}]}, {'uuid': '2', 'name': 'b', 'netDevs': []}]
    assert pcm.match_vm_by_macs(['02:00:5E:4B:5C:5E'], vms)['uuid'] == '1'
    assert pcm.match_vm_by_macs(['00:11:22:33:44:55'], vms) is None
    with pytest.raises(pcm.ProxyError):
        pcm.certificate_fingerprint('http://proxy:8083')


def test_chain_naming_matches_the_proxy():
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'proxy'))
    try:
        saved = sys.modules.pop('manifest', None)
        pm = importlib.import_module('manifest')
    finally:
        sys.path.pop(0)
        sys.modules.pop('manifest', None)
        if saved:
            sys.modules['manifest'] = saved
    for name, uuid in (('exptest', '3cf115a9-1111-4111-8111-111111111111'), ('My VM (prod)', 'abcdef12-0000-0000-0000-000000000000')):
        assert mn.chain_dirname(name, uuid) == pm.chain_dirname(name, uuid)
        assert mn.chain_dirname(name, uuid, '20261021-190000') == pm.chain_dirname(name, uuid, '20261021-190000')
    assert mn.chain_dirname('exptest', '3cf115a9-x', '20261021-190000') == 'exptest_3cf115a9_20261021-190000.chain'
    for kind, seq in (('full', 0), ('delta', 3), ('full', 14)):
        assert mn.point_dirname(kind, seq) == pm.point_dirname(kind, seq)


class _FakeHC:
    """Enough of the HyperCore client to drive one incremental run."""
    DISK_TYPES = hcm.HyperCoreClient.DISK_TYPES
    UTILITY_TYPES = hcm.HyperCoreClient.UTILITY_TYPES

    def __init__(self):
        self.calls = []; self.snaps = {}; self.devices = {}; self.n = 0
        self.vm = {'uuid': 'vm-1', 'name': 'exptest', 'mem': 1, 'numVCPU': 1, 'machineType': 'scale-uefi-tpm-9.5', 'operatingSystem': 'os_other',
                   'cpuType': 'c', 'tags': 't', 'bootDevices': ['disk-1'], 'netDevs': [{'macAddress': 'AA'}],
                   'blockDevs': [{'uuid': 'disk-1', 'type': 'VIRTIO_DISK', 'capacity': 4 << 20}, {'uuid': 'nv-1', 'type': 'NVRAM', 'capacity': 540672}]}

    def get_vm(self, u): return self.vm
    def backup_devices(self, vm): return hcm.HyperCoreClient.backup_devices(self, vm)
    def definition_of(self, vm): return hcm.HyperCoreClient.definition_of(self, vm)
    def snapshot_serials(self, s): return hcm.HyperCoreClient.snapshot_serials(s)
    def task_status(self, tag): return {'state': 'COMPLETE'}
    def update_status(self): return {'updateStatus': {'masterState': 'COMPLETE'}}
    def list_nodes(self): return [{'uuid': 'n1', 'lanIP': '10.0.0.241', 'networkStatus': 'ONLINE'}]
    quiesced = True
    def create_snapshot(self, vm, label, quiesce=True, retain_days=None):
        self.n += 1; u = f'snap-{self.n}'; self.snaps[u] = {'uuid': u, 'state': 'CREATED', 'label': label, 'quiesced': self.quiesced, 'retain_days': retain_days,
                                                            'deviceSnapshots': [{'uuid': 'disk-1', 'serialNumber': 10 + self.n}, {'uuid': 'nv-1', 'serialNumber': 10 + self.n}]}
        self.calls.append(('snapshot', label)); return f'task-{u}', u
    def get_snapshot(self, u): return self.snaps.get(u)
    def delete_snapshot(self, u): self.snaps.pop(u, None); self.calls.append(('delete_snapshot', u)); return 'task'
    def clone_device(self, dev, snap, target, cap, read_only=True, dev_type='VIRTIO_DISK', tiering=None):
        self.n += 1; u = f'clone-{self.n}'; self.devices[u] = (dev, target, cap, read_only); self.calls.append(('clone', dev, target, dev_type)); return 'task', u
    def delete_block_device(self, u): self.devices.pop(u, None); self.calls.append(('delete_clone', u)); return 'task'
    def snap_diff(self, dev, a, b):
        self.calls.append(('snapdiff', dev, a, b)); return [{'lower': 0, 'upper': 3}] if a == 0 else [{'lower': 1, 'upper': 1}]


class _FakePC:
    def __init__(self):
        self.jobs = []; self.requests = []; self.delete_busy = 0
        self.mount = {'id': 'm1', 'locked': []}
        self.inventory = {'systems': [{'kind': 'linux', 'os': {'PRETTY_NAME': 'Ubuntu 24.04 LTS'}, 'package_count': 712}], 'notes': []}
    def _request(self, method, path, **kw):
        self.requests.append((method, path, kw.get('json') or kw.get('params')))
        if method == 'POST' and path == '/mounts':
            if isinstance(self.mount, Exception): raise self.mount
            return dict(self.mount)
        if path.endswith('/inventory'):
            if isinstance(self.inventory, Exception): raise self.inventory
            return self.inventory
        if method == 'DELETE':
            if self.delete_busy:
                self.delete_busy -= 1
                raise inc.ProxyError('proxy returned 409: a download from mount m1 is still running')
            return {'ok': True}
        raise AssertionError((method, path))
    def submit(self, kind, body): self.jobs.append((kind, body)); return f'job-{len(self.jobs)}'
    def wait(self, job_id, on_progress=None, timeout=0, poll=0):
        kind, body = self.jobs[int(job_id.split('-')[1]) - 1]
        if on_progress: on_progress({'blocks_total': 4, 'blocks_done': 4, 'devices_done': 1, 'devices_total': 2})
        if kind == 'backup':
            return {'state': 'done', 'result': {'point_dir': 'base' if body['point']['kind'] == 'full' else f"delta-{body['point']['seq']:04d}",
                                                'bytes_written': 4 << 20, 'duration_s': 1.5, 'devices': [], 'chain_dir': 'x'}}
        if kind == 'verify':
            return {'state': 'done', 'result': dict(self.verify_result)}
        if kind == 'synthesize':
            if self.synth_error:
                raise inc.ProxyError(self.synth_error)
            return {'state': 'done', 'result': {'chain_dir': body['new_chain_dir'], 'point_dir': 'base', 'bytes_written': 6 << 20,
                                                'duration_s': 2.0, 'devices': [{'uuid': 'disk-1'}]}}
        return {'state': 'done', 'result': {'dirs': {}}}
    verify_result = {'ok': True, 'points': {'base': {'ok': True, 'mismatches': []}}, 'bytes': 4 << 20, 'duration_s': 0.1}
    synth_error = None


class _FakeDB:
    def __init__(self):
        self.runs = {}; self.chains = {}; self.points = []; self.next = 1
        self.plan = {'id': 4, 'cluster_id': 'c1', 'vm_uuid': 'vm-1', 'vm_name': 'exptest', 'enabled': True, 'cluster_enabled': True,
                     'mode': 'incremental', 'retention': 14, 'retention_days': None, 'full_every_n': 14}
    def get_schedule(self, pid): return self.plan
    def is_run_active(self, pid): return False
    def start_run(self, pid, policy_id=None, occurrence=None): self.runs[1] = {'id': 1}; return 1
    def update_run(self, rid, **f): self.runs[rid].update(f)
    def share_for_cluster(self, cid): return {'id': 9, 'uri_base': 'smb://nas/share', 'username': 'u', 'password': 'p'}
    def get_active_chain(self, pid):
        act = [c for c in self.chains.values() if c['status'] == 'active' and c['plan_id'] == pid]; return act[-1] if act else None
    def last_point(self, cid):
        pts = [p for p in self.points if p['chain_id'] == cid and p['status'] == 'ok']; return pts[-1] if pts else None
    def update_chain(self, cid, **f): self.chains[cid].update(f)
    def add_chain(self, plan, target_id, slug, chain_dir):
        cid = self.next; self.next += 1
        self.chains[cid] = {'id': cid, 'plan_id': plan['id'], 'cluster_id': plan['cluster_id'], 'status': 'active', 'chain_dir': chain_dir, 'next_seq': 0, 'runs_since_full': 0,
                            'anchor_snapshot_uuid': None, 'last_serials': None, 'target_id': target_id}; return cid
    def get_chain(self, cid): return self.chains.get(cid)
    def get_chains(self, cid, include_deleted=False): return [c for c in self.chains.values() if c['cluster_id'] == cid]
    def get_share(self, sid, with_secret=False): return {'id': 9, 'uri_base': 'smb://nas/share', 'username': 'u', 'password': 'p'}
    def add_point(self, chain_id, seq, kind, dir_, serials, blocks, bw, dur, files, definition, run_id, quiesced=None, synthetic=False):
        pid = 100 + len(self.points); self.points.append({'id': pid, 'chain_id': chain_id, 'seq': seq, 'kind': kind, 'dir': dir_, 'status': 'ok',
                                                          'created_at': NOW, 'serials': serials, 'definition': definition, 'quiesced': quiesced,
                                                          'synthetic': synthetic}); return pid
    def points_for_plan_retention(self, pid):
        return [dict(p, chain_dir=self.chains[p['chain_id']]['chain_dir'], target_id=9) for p in self.points if p['status'] == 'ok']
    def get_points(self, cid, include_pruned=False): return [p for p in self.points if p['chain_id'] == cid and (include_pruned or p['status'] == 'ok')]
    def update_point(self, pid, **f): [p.update(f) for p in self.points if p['id'] == pid]
    def update_proxy(self, pid, **f): pass
    def get_proxies(self, cid, enabled_only=False): return [{'id': 7, 'vm_uuid': 'proxy-vm', 'last_seen_at': None, 'version': self.proxy_version}]
    def get_proxy(self, pid, with_secret=False): return {'id': 7, 'name': 'px', 'url': 'http://px:8083', 'token': 't', 'vm_uuid': 'proxy-vm', 'tls_fingerprint': None, 'tls_verify': False,
                                                         'version': self.proxy_version}
    proxy_version = '0.7.0'
    # vulnerability scan (vulnscan.py): off unless a test switches it on
    scan = {'enabled': False, 'time_limit_seconds': 300}
    def scan_settings_for_cluster(self, cid): return dict(self.scan)
    def start_scan(self, cid, vm_uuid, vm_name, source, run_id=None, proxy_id=None, tags=None):
        self.scans = getattr(self, 'scans', [])
        self.scans.append({'id': len(self.scans) + 1, 'cluster_id': cid, 'vm_uuid': vm_uuid, 'source': source, 'run_id': run_id, 'tags': tags,
                           'status': 'running', 'leftover_clones': [], 'mount_id': None, 'snapshot_uuid': None, 'proxy_id': proxy_id,
                           'started_at': datetime.now(timezone.utc), 'finished_at': None}); return len(self.scans)
    def open_scans(self):
        return [dict(x) for x in getattr(self, 'scans', []) if x['status'] == 'running' or x['mount_id'] or x['snapshot_uuid'] or x['leftover_clones']]
    def update_scan(self, sid, **f): self.scans[sid - 1].update(f)
    def store_inventory(self, cid, vm_uuid, dig, data):
        self.inventories = getattr(self, 'inventories', {})
        new = dig not in self.inventories
        self.inventories.setdefault(dig, (len(self.inventories) + 1, data)); return self.inventories[dig][0], new
    def last_scans(self, cids): return {}
    def vm_mitigation_checks(self, cluster_id, vm_uuid): return list(getattr(self, "mitigation_checks", []))
    def last_scan(self, cid, vm_uuid, read_only=False):
        rows = [s for s in getattr(self, 'scans', []) if s['vm_uuid'] == vm_uuid and (not read_only or s['status'] in ('ok', 'partial', 'unchanged'))]
        return rows[-1] if rows else None


@pytest.fixture
def world(monkeypatch):
    fdb, fhc, fpc = _FakeDB(), _FakeHC(), _FakePC()
    monkeypatch.setattr(inc, 'db', fdb)
    monkeypatch.setattr(inc.vulnscan, 'db', fdb)
    fdb.kicks = []
    monkeypatch.setattr(inc.vulnscan.vulnmatch, 'kick', lambda: fdb.kicks.append(1))
    monkeypatch.setattr(inc.jobs, 'client_for', lambda cid: fhc)
    monkeypatch.setattr(inc.jobs, 'location_for_cluster', lambda cid: {'tenant': 'Amsterdam', 'base': 'smb://nas/share/Amsterdam'})
    monkeypatch.setattr(inc, 'proxy_client_for', lambda p: fpc)
    monkeypatch.setattr(inc.time, 'sleep', lambda s: None)
    monkeypatch.setattr(inc.jobs.time, 'sleep', lambda s: None)
    monkeypatch.setattr(inc.jobs, 'CFG', types.SimpleNamespace(preflight_wait_hours=0, preflight_poll_seconds=0, task_timeout_hours=8, poll_interval_seconds=0))
    inc.jobs._PREFLIGHT_CACHE.clear()
    return types.SimpleNamespace(db=fdb, hc=fhc, pc=fpc)


def test_first_run_is_a_full_and_second_a_delta(world):
    inc.run_incremental(4)
    run = world.db.runs[1]
    assert run['status'] == 'COMPLETE', run
    assert run['point_kind'] == 'full' and run['blocks_changed'] == 5, run      # 4 disk blocks + 1 NVRAM block
    kind, body = world.pc.jobs[0]
    assert kind == 'backup' and body['point'] == {'kind': 'full', 'seq': 0, 'previous_seq': None}
    assert body['folder'] == 'Amsterdam' and body['target']['password'] == 'p' and body['definition']['netDevs'][0]['macAddress'] == 'AA'
    assert [d['clone_uuid'] for d in body['devices']] == ['clone-2', 'clone-3'] and body['devices'][1]['size'] == 1 << 20
    chain = world.db.chains[1]
    assert chain['anchor_snapshot_uuid'] == 'snap-1' and chain['next_seq'] == 1 and chain['last_serials'] == {'disk-1': 11, 'nv-1': 11}
    # the chain directory is unique per chain (a later full starts a new chain of the same VM) and the proxy is told its name
    assert re.fullmatch(r'Amsterdam/exptest_vm-1_\d{8}-\d{6}\.chain', chain['chain_dir']), chain['chain_dir']
    assert body['chain_dir'] == chain['chain_dir']
    assert not world.hc.devices, 'clones detached after the run'
    assert ('snapdiff', 'disk-1', 0, 11) in world.hc.calls
    # second run: delta against serial 11, old anchor removed, new anchor kept
    world.db.runs.clear(); world.db.start_run(4)
    inc.run_incremental(4)
    run = world.db.runs[1]
    assert run['status'] == 'COMPLETE' and run['point_kind'] == 'delta', run
    kind, body = world.pc.jobs[1]
    assert body['point'] == {'kind': 'delta', 'seq': 1, 'previous_seq': 0}
    assert ('snapdiff', 'disk-1', 11, 14) in world.hc.calls and ('delete_snapshot', 'snap-1') in world.hc.calls
    assert list(world.hc.snaps) == ['snap-4'] and world.db.chains[1]['runs_since_full'] == 1
    assert world.db.chains[1]['active_clones'] == []


def test_anchor_carries_a_retention_deadline_and_the_point_records_quiesce(world):
    """The SDK rules: every snapshot we leave behind sets localRetainUntilTimestamp (it cannot be
    extended later), and whether the point was quiesced is catalogued because the restore UI is asked."""
    inc.run_incremental(4)
    snap = world.hc.snaps['snap-1']
    assert snap['retain_days'] == inc.CFG.anchor_retain_days == 60
    assert world.db.points[0]['quiesced'] is True
    world.hc.quiesced = False
    world.db.runs.clear(); world.db.start_run(4); inc.run_incremental(4)
    assert world.db.points[1]['quiesced'] is False and 'crash-consistent' in world.db.runs[1]['message']


def test_resized_disk_is_copied_in_full_inside_the_delta(world):
    """snapDiff reports nothing for a grown region, so a disk whose capacity changed since the
    previous point gets the allocation map (from serial 0) and the `full` flag for the proxy."""
    inc.run_incremental(4)
    world.hc.vm['blockDevs'][0]['capacity'] = 8 << 20                       # grown from 4 to 8 MiB
    world.db.runs.clear(); world.db.start_run(4); inc.run_incremental(4)
    run = world.db.runs[1]
    assert run['status'] == 'COMPLETE' and run['point_kind'] == 'delta', run
    assert 'changed size (4 -> 8 MiB)' in run['message'] and 'copied in full' in run['message']
    _, body = world.pc.jobs[1]
    disk = body['devices'][0]
    assert disk['full'] is True and disk['full_map'] == disk['map'] and disk['size'] == 8 << 20
    assert ('snapdiff', 'disk-1', 0, 14) in world.hc.calls and ('snapdiff', 'disk-1', 11, 14) not in world.hc.calls
    assert inc.resized_devices([{'uuid': 'a', 'type': 'VIRTIO_DISK', 'capacity': 5}], {'blockDevs': [{'uuid': 'a', 'capacity': 5}]}) == {}
    assert inc.resized_devices([{'uuid': 'a', 'type': 'VIRTIO_DISK', 'capacity': 5}], None) == {}, 'no previous point: nothing to compare'


def test_transient_500_is_retried_and_other_errors_are_not(world):
    attempts = []

    def flaky(*a, **kw):
        attempts.append(1)
        if len(attempts) < 3:
            raise hcm.HyperCoreError('HyperCore API 500 on /VirDomainSnapshot: An internal error occurred', 500)
        return world.hc.__class__.create_snapshot(world.hc, *a, **kw)
    world.hc.create_snapshot = flaky
    inc.run_incremental(4)
    assert world.db.runs[1]['status'] == 'COMPLETE' and len(attempts) == 3
    with pytest.raises(hcm.HyperCoreError, match='403'):
        inc.jobs.retry_transient(lambda: (_ for _ in ()).throw(hcm.HyperCoreError('Permission denied (403)', 403)), 'x')
    assert hcm.HyperCoreError('x', 500).transient and not hcm.HyperCoreError('x', 400).transient
    assert hcm.HyperCoreError('timed out waiting for CV refresh').transient


def test_preflight_rules_and_a_deferred_run():
    pf = inc.jobs.preflight_of
    assert pf({'updateStatus': {'masterState': 'COMPLETE'}}, [{'networkStatus': 'ONLINE'}])['ok']
    assert pf({}, [])['ok'], 'a cluster that never updated has no status'
    up = pf({'updateStatus': {'masterState': 'RUNNING', 'toVersion': '9.9.0', 'percent': '40'}}, [{'networkStatus': 'ONLINE'}])
    assert not up['ok'] and up['kind'] == 'update' and '9.9.0' in up['detail'] and '40%' in up['detail']
    # 9.8.7 lab, Nov 2026: a pre-check stopped the update and the file stays like this for good
    term = {'updateStatus': {'masterState': 'TERMINATING', 'toVersion': '9.8.7.229077', 'percent': '4',
            'status': {'node': '10.20.30.241', 'usernotes': 'UPDATE TERMINATED: SecureBoot needs to be disabled on this node.'}}}
    t = pf(term, [{'networkStatus': 'ONLINE'}])
    assert t['ok'] and t['warning']['kind'] == 'update_terminated'
    assert t['warning']['detail'] == ('cluster update to 9.8.7.229077 was terminated at 4% on node 10.20.30.241: '
                                      'SecureBoot needs to be disabled on this node')
    assert pf(term, [{'lanIP': '10.0.0.242', 'networkStatus': 'OFFLINE'}])['kind'] == 'node', 'a missing node still blocks'
    assert 'warning' not in pf({'updateStatus': {'masterState': 'COMPLETE'}}, [])
    node = pf({}, [{'lanIP': '10.0.0.242', 'networkStatus': 'OFFLINE', 'uuid': 'n2'}, {'lanIP': '10.0.0.241', 'networkStatus': 'ONLINE'}])
    assert not node['ok'] and node['kind'] == 'node' and node['nodes'] == [{'lan_ip': '10.0.0.242', 'status': 'OFFLINE', 'uuid': 'n2'}]
    assert 'Scale Computing support' in inc.jobs.DEFERRED_HINT['node']


def test_run_is_deferred_while_a_node_is_missing(world):
    world.hc.list_nodes = lambda: [{'uuid': 'n2', 'lanIP': '10.0.0.242', 'networkStatus': 'OFFLINE'}]
    inc.run_incremental(4)
    run = world.db.runs[1]
    assert run['status'] == 'SKIPPED' and run['message'].startswith('Deferred: node not online: 10.0.0.242 (OFFLINE)')
    assert 'evicted' in run['message'] and not world.hc.snaps and not world.pc.jobs, 'nothing touched the cluster'
    # the wait loop reports the reason once and gives up at the deadline; a healthy cluster passes at once
    seen = []
    assert inc.jobs.wait_until_clear(world.hc, seen.append, max_hours=0, poll_seconds=0)['ok'] is False and len(seen) == 1
    world.hc.list_nodes = lambda: [{'networkStatus': 'ONLINE'}]
    assert inc.jobs.wait_until_clear(world.hc, seen.append, max_hours=0, poll_seconds=0)['ok'] and len(seen) == 1


def test_vm_lock_is_one_object_per_vm():
    a, b = inc.vm_lock('c1', 'vm-1'), inc.vm_lock('c1', 'vm-1')
    assert a is b and inc.vm_lock('c1', 'vm-2') is not a and inc.vm_lock('c2', 'vm-1') is not a


def test_missing_anchor_falls_back_to_full_with_a_note(world):
    inc.run_incremental(4)
    world.hc.snaps.clear()                       # someone deleted the reference snapshot
    world.db.runs.clear(); world.db.start_run(4)
    inc.run_incremental(4)
    run = world.db.runs[1]
    assert run['point_kind'] == 'full' and 'reference snapshot missing' in run['message']
    assert world.db.chains[1]['status'] == 'retired' and world.db.chains[2]['status'] == 'active'


def test_proxy_failure_cleans_up_clones_and_new_anchor(world, monkeypatch):
    def boom(job_id, on_progress=None, timeout=0, poll=0):
        raise inc.ProxyError('disk full on target')
    monkeypatch.setattr(world.pc, 'wait', boom)
    inc.run_incremental(4)
    run = world.db.runs[1]
    assert run['status'] == 'ERROR' and 'disk full' in run['message']
    assert not world.hc.devices and not world.hc.snaps, 'clones and the new anchor are gone'
    assert world.db.chains[1]['active_clones'] == [] and world.db.chains[1]['anchor_snapshot_uuid'] is None


def test_scheduled_full_starts_a_new_chain(world):
    world.db.plan['full_every_n'] = 2
    for _ in range(4):
        world.db.runs.clear(); world.db.start_run(4); inc.run_incremental(4)
    kinds = [body['point']['kind'] for _, body in world.pc.jobs if _ == 'backup']
    assert kinds == ['full', 'delta', 'delta', 'full']
    assert [c['status'] for c in world.db.chains.values()] == ['retired', 'active']


def test_delta_with_no_disk_changes_is_skipped(world, monkeypatch):
    inc.run_incremental(4)
    monkeypatch.setattr(world.hc, 'snap_diff', lambda dev, a, b: [{'lower': 0, 'upper': 3}] if a == 0 else [])
    world.db.runs.clear(); world.db.start_run(4)
    inc.run_incremental(4)
    run = world.db.runs[1]
    assert run['status'] == 'COMPLETE' and run['blocks_changed'] == 0 and 'nothing written' in run['message']
    assert len([k for k, _ in world.pc.jobs if k == 'backup']) == 1, 'no proxy job for an unchanged VM'
    assert list(world.hc.snaps) == ['snap-1'], 'the previous anchor is kept, the unneeded one removed'
    assert not world.hc.devices and world.db.chains[1]['next_seq'] == 1


def test_https_proxy_without_pin_or_ca_is_refused():
    pc = pcm.ProxyClient('https://10.0.0.5:8083', 't')
    with pytest.raises(pcm.ProxyError, match='pinned'):
        pc.health()
    assert pcm.ProxyClient('https://10.0.0.5:8083', 't', tls_verify=True).fingerprint is None
    assert pcm.ProxyClient('https://10.0.0.5:8083', 't', tls_fingerprint='AB:CD').fingerprint == 'abcd'


def test_deleting_a_chain_releases_its_anchor_snapshot(world):
    """A deleted chain's reference snapshot has no use; leaving it would pile up snapshots on the VM."""
    inc.run_incremental(4)
    chain = world.db.chains[1]
    assert chain['anchor_snapshot_uuid'] == 'snap-1' and 'snap-1' in world.hc.snaps
    inc.release_anchor(chain)
    assert ('delete_snapshot', 'snap-1') in world.hc.calls and 'snap-1' not in world.hc.snaps
    assert world.db.chains[1]['anchor_snapshot_uuid'] is None
    inc.release_anchor(world.db.chains[1])                        # idempotent
    assert world.hc.calls.count(('delete_snapshot', 'snap-1')) == 1


def test_verify_results_stamp_passing_points_and_flag_corrupt_ones(world):
    db = world.db
    cid = db.add_chain(db.plan, 9, 'Amsterdam', 'Amsterdam/exptest_vm-1.chain')
    db.add_point(cid, 0, 'full', 'base', {}, 4, 4 << 20, 1.0, [], {}, 1)
    db.add_point(cid, 1, 'delta', 'delta-0001', {}, 1, 1 << 20, 0.5, [], {}, 2)
    db.add_point(cid, 2, 'delta', 'delta-0002', {}, 1, 1 << 20, 0.5, [], {}, 3)
    base, d1, d2 = db.points
    # a restore of seq 1 verifies base + delta-0001 only; delta-0002 is not touched
    world.pc.verify_result = {'ok': False, 'points': {'base': {'ok': True, 'mismatches': []},
                                                     'delta-0001': {'ok': False, 'mismatches': ['disk.qcow2: checksum differs', 'nvram-x.qcow2: missing']}}}
    res = inc.verify_chain(db.get_chain(cid), db.get_share(9), world.pc, upto_seq=1)
    assert world.pc.jobs[-1] == ('verify', {'target': {'uri': 'smb://nas/share', 'username': 'u', 'password': 'p'}, 'chain_dir': 'Amsterdam/exptest_vm-1.chain', 'upto_seq': 1})
    assert res['ok'] is False and res['failed'] == {'delta-0001': 'disk.qcow2: checksum differs; nvram-x.qcow2: missing'}
    assert base['verified_at'] and base.get('verify_error') is None
    assert d1['verify_error'] == 'disk.qcow2: checksum differs; nvram-x.qcow2: missing' and 'verified_at' not in d1
    assert 'verified_at' not in d2 and 'verify_error' not in d2
    # a later clean verify of the whole chain clears the error
    world.pc.verify_result = {'ok': True, 'points': {d: {'ok': True, 'mismatches': []} for d in ('base', 'delta-0001', 'delta-0002')}}
    res = inc.verify_chain(db.get_chain(cid), db.get_share(9), world.pc)
    assert res['ok'] and res['failed'] == {} and 'upto_seq' not in world.pc.jobs[-1][1]
    assert all(p['verified_at'] and p['verify_error'] is None for p in db.points)
    assert inc.verify_progress_text({'points_total': 3, 'points_done': 1, 'bytes_total': 6 << 20, 'bytes_done': 3 << 20}) == 'verifying chain: point 2/3, 3/6 MiB'
    assert inc.verify_progress_text({}) == 'verifying chain'


def test_manual_verify_runs_in_the_background_and_a_failure_raises_an_alert(world):
    import time as _t
    db = world.db
    cid = db.add_chain(db.plan, 9, 'Amsterdam', 'Amsterdam/exptest_vm-1.chain')
    db.add_point(cid, 0, 'full', 'base', {}, 4, 4 << 20, 1.0, [], {}, 1)
    entry = inc.start_verify(cid)
    for _ in range(200):
        if entry['state'] != 'running':
            break
        _t.sleep(0.01)
    assert entry['state'] == 'done' and entry['result']['ok'] and inc.verify_status(cid) is entry
    assert db.points[0]['verified_at']
    with pytest.raises(inc.IncrementalError):
        inc.start_verify(999)
    # a failing point opens one alert (for the mail and the cluster card); failing again opens no second one;
    # passing again closes it
    alerts = []
    db.raise_verify_alert = lambda kind, chain, pt, detail: alerts.append((kind, chain['id'], pt['id'], detail)) or True
    db.resolve_verify_alerts = lambda **kw: alerts.append(('resolved', kw)) or 1
    world.pc.verify_result = {'ok': False, 'points': {'base': {'ok': False, 'mismatches': ['disk.qcow2: checksum differs']}}}
    res = inc.verify_chain(db.get_chain(cid), db.get_share(9), world.pc)
    assert not res['ok'] and db.points[0]['verify_error'] == 'disk.qcow2: checksum differs'
    assert db.points[0]['verify_checked_at'], 'a failed attempt is recorded too'
    assert alerts == [('failed', cid, db.points[0]['id'], 'disk.qcow2: checksum differs')]
    world.pc.verify_result = {'ok': True, 'points': {'base': {'ok': True, 'mismatches': []}}}
    inc.verify_chain(db.get_chain(cid), db.get_share(9), world.pc)
    assert alerts[-1] == ('resolved', {'point_id': db.points[0]['id'], 'kind': 'failed'})


class _CdHC:
    """A proxy VM with its cloud-init ISO still attached; delete is refused while it runs."""
    def __init__(self, running=True):
        self.running = running; self.calls = []
        self.vm = {'uuid': 'proxy-vm', 'state': 'RUNNING' if running else 'SHUTOFF',
                   'blockDevs': [{'uuid': 'nv', 'type': 'NVRAM', 'path': 'scribe/nv'},
                                 {'uuid': 'cd', 'type': 'IDE_CDROM', 'name': 'cloud-init-30115aab.iso', 'path': 'scribe/iso'},
                                 {'uuid': 'cd2', 'type': 'IDE_CDROM', 'name': '', 'path': ''},
                                 {'uuid': 'disk', 'type': 'VIRTIO_DISK', 'path': 'scribe/disk'}]}
    def get_vm(self, u): return self.vm if u == 'proxy-vm' else None
    def task_status(self, tag): return {'state': 'COMPLETE'}
    def delete_block_device(self, u):
        self.calls.append(('delete', u))
        if self.running:
            raise hcm.HyperCoreError("HyperCore API 500 on /VirDomainBlockDevice/cd: Unable to delete block device from VM '%@': Still in use", 500)
        self.vm['blockDevs'] = [b for b in self.vm['blockDevs'] if b['uuid'] != u]; return 'task'
    def patch_block_device(self, u, **f):
        self.calls.append(('patch', u, f)); [b.update(f, name='') for b in self.vm['blockDevs'] if b['uuid'] == u]; return 'task'
    def list_snapshots(self): return []


def test_cloud_init_iso_is_ejected_while_running_and_deleted_when_off(monkeypatch):
    monkeypatch.setattr(inc.time, 'sleep', lambda s: None)
    hc = _CdHC(running=True)
    assert inc.remove_cloud_init_disk(hc, 'proxy-vm') == 'ejected'
    assert hc.calls == [('delete', 'cd'), ('patch', 'cd', {'path': ''})], 'only the cloud-init CD-ROM is touched, the empty one is left alone'
    assert inc.remove_cloud_init_disk(hc, 'proxy-vm') is None, 'nothing left to do once ejected'
    hc = _CdHC(running=False)
    assert inc.remove_cloud_init_disk(hc, 'proxy-vm') == 'deleted' and [b['uuid'] for b in hc.vm['blockDevs']] == ['nv', 'cd2', 'disk']
    assert inc.remove_cloud_init_disk(hc, 'missing') is None


def test_daily_sweep_removes_cloud_init_isos_of_registered_proxies(world, monkeypatch):
    hc = _CdHC(running=True)
    monkeypatch.setattr(inc.jobs, 'client_for', lambda cid: hc)
    monkeypatch.setattr(world.db, 'chains_with_clones', lambda: [], raising=False)
    out = inc.sweep_cluster('c1')
    assert out == {'snapshots': 0, 'clones': 0, 'cloud_init': 1} and ('patch', 'cd', {'path': ''}) in hc.calls
    assert inc.sweep_cluster('c1')['cloud_init'] == 0, 'idempotent'


class _VmHC:
    """Just enough cluster for remove_proxy_vm: an inventory, actions and tasks that complete."""
    def __init__(self, vms):
        self.vms, self.calls = vms, []
    def list_vms_full(self): return list(self.vms)
    def vm_action(self, u, a): self.calls.append(('action', u, a)); return 't1'
    def delete_vm(self, u): self.calls.append(('delete', u)); return 't2'
    def task_status(self, tag): return {'state': 'COMPLETE'}


def test_remove_proxy_vm_powers_off_and_deletes_a_deployed_vm():
    hc = _VmHC([{'uuid': 'pv', 'name': 'hcm-proxy-01', 'tags': 'hcm-proxy,anti_other', 'state': 'RUNNING'}])
    assert inc.remove_proxy_vm(hc, 'pv') == 'deleted'
    assert hc.calls == [('action', 'pv', 'STOP'), ('delete', 'pv')]


def test_remove_proxy_vm_skips_the_power_off_when_already_off():
    hc = _VmHC([{'uuid': 'pv', 'name': 'hcm-proxy-01', 'tags': 'hcm-proxy', 'state': 'SHUTOFF'}])
    assert inc.remove_proxy_vm(hc, 'pv') == 'deleted' and hc.calls == [('delete', 'pv')]


def test_remove_proxy_vm_leaves_a_vm_it_did_not_deploy():
    hc = _VmHC([{'uuid': 'pv', 'name': 'fileserver', 'tags': 'prod', 'state': 'RUNNING'}])
    with pytest.raises(inc.IncrementalError, match='no hcm-proxy tag'):
        inc.remove_proxy_vm(hc, 'pv')
    assert hc.calls == [], 'nothing is stopped or deleted'


def test_remove_proxy_vm_reports_a_vm_that_is_gone():
    hc = _VmHC([])
    assert inc.remove_proxy_vm(hc, 'pv') == 'not_found' and hc.calls == []


def test_run_records_where_the_time_went(world):
    """Learning backup durations needs the copy separated from the waits: the proxy's own copy time,
    the wait for the proxy lock and the remaining overhead are stored on the run."""
    inc.run_incremental(4)
    run = world.db.runs[1]
    assert run['work_started_at'] is not None
    assert run['copy_seconds'] == 1.5 and run['lock_wait_seconds'] >= 0 and run['overhead_seconds'] >= 0


def _next_run(world, full=None):
    world.db.runs.clear(); world.db.start_run(4)
    inc.run_incremental(4, full=full)
    return world.db.runs[1]


def test_synthetic_full_moves_the_chain_on_without_reading_the_vm(world):
    """Tonight's delta is copied as usual; then the chain is verified up to it, the proxy builds a
    new chain whose base is that point, the anchor moves to the new chain and the old one retires."""
    world.db.update_schedule = lambda pid, **f: world.db.plan.update(f)
    inc.run_incremental(4)                                                     # base of chain 1
    run = _next_run(world, 'synthetic')
    assert run['status'] == 'COMPLETE' and run['point_kind'] == 'delta', run
    assert 'synthetic full built' in run['message'] and run['synth_seconds'] >= 0 and not run.get('notice')
    kinds = [k for k, _ in world.pc.jobs]
    assert kinds == ['backup', 'backup', 'verify', 'synthesize'], kinds
    verify_body, synth_body = world.pc.jobs[2][1], world.pc.jobs[3][1]
    assert verify_body['upto_seq'] == 1 and synth_body['seq'] == 1 and synth_body['chain_dir'] == world.db.chains[1]['chain_dir']
    old, new = world.db.chains[1], world.db.chains[2]
    assert old['status'] == 'retired' and old['anchor_snapshot_uuid'] is None, 'the old chain must never delete the anchor'
    assert new['status'] == 'active' and new['anchor_snapshot_uuid'] == 'snap-4' and new['next_seq'] == 1 and new['chain_dir'] == synth_body['new_chain_dir']
    syn = world.db.points[-1]
    assert syn['chain_id'] == 2 and syn['kind'] == 'full' and syn['synthetic'] is True and syn['seq'] == 0
    assert list(world.hc.snaps) == ['snap-4'], 'one anchor, held by the new chain'
    # the next delta continues on the new chain against the same anchor: no full read
    run = _next_run(world, 'none')
    assert run['point_kind'] == 'delta' and world.pc.jobs[-1][1]['point'] == {'kind': 'delta', 'seq': 1, 'previous_seq': 0}
    assert world.pc.jobs[-1][1]['chain_dir'] == new['chain_dir']


def test_a_failed_synthetic_full_keeps_the_chain_and_asks_for_a_real_full(world):
    world.db.update_schedule = lambda pid, **f: world.db.plan.update(f)
    inc.run_incremental(4)
    world.pc.verify_result = {'ok': False, 'points': {'delta-0001': {'ok': False, 'mismatches': ['x: checksum differs']}}}
    run = _next_run(world, 'synthetic')
    assert run['status'] == 'COMPLETE' and run['notice'] == 'synthetic_failed' and 'failed its verification' in run['message']
    assert world.db.plan['force_full'] is True and world.db.chains[1]['status'] == 'active' and len(world.db.chains) == 1
    assert 'synthesize' not in [k for k, _ in world.pc.jobs]
    # the next run reads the VM in full and clears the request
    run = _next_run(world, 'none')
    assert run['point_kind'] == 'full' and 'synthetic full could not be built' in run['message']
    assert world.db.plan['force_full'] is False


def test_a_proxy_error_while_synthesizing_cleans_up_the_new_chain(world):
    world.db.update_schedule = lambda pid, **f: world.db.plan.update(f)
    inc.run_incremental(4)
    world.pc.synth_error = 'disk full on target'
    run = _next_run(world, 'synthetic')
    assert run['status'] == 'COMPLETE' and run['notice'] == 'synthetic_failed' and 'disk full' in run['message']
    assert world.pc.jobs[-1][0] == 'delete_chain' and world.pc.jobs[-1][1]['chain_dir'] == world.pc.jobs[-2][1]['new_chain_dir']
    assert world.db.plan['force_full'] is True and len(world.db.chains) == 1 and world.db.chains[1]['anchor_snapshot_uuid'] == 'snap-4'


def test_pick_proxy_prefers_an_idle_proxy(monkeypatch):
    old = datetime(2026, 10, 1, tzinfo=timezone.utc)
    rows = [{'id': 71, 'vm_uuid': 'a', 'last_seen_at': old}, {'id': 72, 'vm_uuid': 'b', 'last_seen_at': old + timedelta(hours=1)}]
    monkeypatch.setattr(inc, 'db', types.SimpleNamespace(get_proxies=lambda cid, enabled_only=False: rows,
                                                         update_proxy=lambda *a, **k: None,
                                                         get_proxy=lambda pid, with_secret=False: {'id': pid}))
    assert inc.pick_proxy('c')['id'] == 71, 'least recently used first'
    lock = inc.proxy_lock(71)
    lock.acquire()
    try:
        assert inc.pick_proxy('c')['id'] == 72, 'a busy proxy goes last'
    finally:
        lock.release()


def test_a_point_the_catalogue_never_recorded_starts_a_new_chain(world, monkeypatch):
    """The proxy finished delta 1 but HCM did not record it (restart, Postgres stall): every later run submitted
    delta 1 again and the proxy refused it ("already exists") for good."""
    world.db.update_schedule = lambda pid, **f: world.db.plan.update(f)
    inc.run_incremental(4)
    real = world.pc.wait

    def exists(job_id, on_progress=None, timeout=0, poll=0):
        kind, body = world.pc.jobs[int(job_id.split('-')[1]) - 1]
        if kind == 'backup' and body['point']['kind'] == 'delta':
            raise inc.ProxyError('point delta-0001 already exists in /mnt/t/Amsterdam/exptest_vm-1_x.chain')
        return real(job_id, on_progress, timeout, poll)
    monkeypatch.setattr(world.pc, 'wait', exists)
    run = _next_run(world)
    assert run['status'] == 'ERROR' and 'new chain with a full' in run['message']
    assert world.db.plan['force_full'] is True
    run = _next_run(world)
    assert run['status'] == 'COMPLETE' and run['point_kind'] == 'full', run
    assert [c['status'] for c in world.db.chains.values()] == ['retired', 'active'] and world.db.plan['force_full'] is False
    assert inc.chain_out_of_step(inc.ProxyError('previous point 3 not in chain'))
    assert not inc.chain_out_of_step(inc.ProxyError('disk full on target'))


def test_a_target_change_starts_a_new_chain_and_old_chains_are_pruned_on_their_own_target(world, monkeypatch):
    """After the folder got another target the next delta went to the new share and failed every night, and
    retention deleted old chains on the new share (a missing directory "deletes" fine) while the data stayed."""
    shares = {9: {'id': 9, 'uri_base': 'smb://old/share', 'username': 'u', 'password': 'p'},
              10: {'id': 10, 'uri_base': 'smb://new/share', 'username': 'u2', 'password': 'p2'}}
    monkeypatch.setattr(world.db, 'get_share', lambda sid, with_secret=False: shares.get(sid))
    monkeypatch.setattr(world.db, 'share_for_cluster', lambda cid: shares[9])
    inc.run_incremental(4)
    monkeypatch.setattr(world.db, 'share_for_cluster', lambda cid: shares[10])
    world.db.plan['retention'] = 1
    run = _next_run(world)
    assert run['status'] == 'COMPLETE' and run['point_kind'] == 'full' and 'target changed' in run['message'], run
    backups = [b for k, b in world.pc.jobs if k == 'backup']
    assert backups[1]['target']['uri'] == 'smb://new/share' and backups[1]['point']['kind'] == 'full'
    assert world.db.chains[1]['status'] == 'deleted' and world.db.chains[2]['target_id'] == 10
    deletes = [b for k, b in world.pc.jobs if k == 'delete_chain']
    assert [d['target']['uri'] for d in deletes] == ['smb://old/share'], 'the old chain goes on its own target'
    # a chain whose target was deleted is left alone, not "deleted" on the current one
    world.db.chains[2]['target_id'] = None
    world.pc.jobs.clear()
    world.db.add_point(2, 1, 'delta', 'delta-0001', {}, 1, 1, 1.0, [], {}, 9)
    msg = inc.apply_retention(world.db.plan, world.pc, shares[10])
    assert world.pc.jobs == [] and 'no longer exists' in msg


def test_daily_sweep_removes_chains_without_points_and_old_restore_dirs_on_their_own_targets(world, monkeypatch):
    """Partial data of a failed full stayed on the share for good when discard_empty_chain could not run."""
    shares = {9: {'id': 9, 'uri_base': 'smb://old/share', 'username': 'u', 'password': 'p'},
              10: {'id': 10, 'uri_base': 'nfs://nas/export', 'username': None, 'password': ''}}
    monkeypatch.setattr(world.db, 'get_share', lambda sid, with_secret=False: shares.get(sid))
    cid = world.db.add_chain(world.db.plan, 9, 'Amsterdam', 'Amsterdam/exptest_vm-1_x.chain')
    asked = []
    world.db.empty_chains = lambda c, older: asked.append(older) or [world.db.chains[cid]]
    world.db.chain_folders = lambda c: [{'target_id': 9, 'folder_slug': 'Amsterdam'}, {'target_id': 10, 'folder_slug': 'Lab'}]
    out = inc.sweep_targets('c1', now=NOW)
    assert out['empty_chains'] == 1 and world.db.chains[cid]['status'] == 'deleted'
    assert asked == [NOW - timedelta(days=1)]
    assert world.pc.jobs[0] == ('delete_chain', {'target': {'uri': 'smb://old/share', 'username': 'u', 'password': 'p'},
                                                 'chain_dir': 'Amsterdam/exptest_vm-1_x.chain'})
    assert world.pc.jobs[1] == ('sweep', {'target': {'uri': 'smb://old/share', 'username': 'u', 'password': 'p'},
                                          'folder': 'Amsterdam', 'older_than_hours': 24})
    assert len(world.pc.jobs) == 2, 'no restore directories on an NFS target'


def test_an_interrupted_delta_makes_the_next_run_a_full(monkeypatch):
    sys.path.insert(0, _BACKUP)
    try:
        saved = {n: sys.modules.pop(n) for n in _CLASH if n in sys.modules}
        sch = importlib.import_module('scheduler')
    finally:
        sys.path.remove(_BACKUP)
        for n in _CLASH:
            sys.modules.pop(n, None)
        sys.modules.update(saved)
    runs = [{'id': 1, 'schedule_id': 4, 'mode': 'incremental', 'point_kind': 'delta', 'blocks_changed': 12, 'task_tag': None},
            {'id': 2, 'schedule_id': 5, 'mode': 'incremental', 'point_kind': 'delta', 'blocks_changed': None, 'task_tag': None}]
    plans, msgs = {}, {}
    monkeypatch.setattr(sch, 'db', types.SimpleNamespace(
        get_active_runs=lambda: runs, update_run=lambda rid, **f: msgs.__setitem__(rid, f['message']),
        update_schedule=lambda pid, **f: plans.__setitem__(pid, f), now_utc=lambda: NOW, get_deployments=lambda: [],
        get_active_restores=lambda: [], get_active_imports=lambda: []))
    sch.reconcile_interrupted()
    assert plans == {4: {'force_full': True}}, 'only the delta that reached the copy'
    assert 'new chain' in msgs[1] and 'continues the chain' in msgs[2]


def test_the_proxy_lock_is_released_when_the_cleanup_itself_fails(world, monkeypatch):
    """A failed proxy job followed by a database error while recording the clones left the proxy locked until the
    service restarted: every later backup and restore on it waited for ever."""
    def boom(job_id, on_progress=None, timeout=0, poll=0):
        raise inc.ProxyError('connection reset')
    monkeypatch.setattr(world.pc, 'wait', boom)
    real = world.db.update_chain

    def stalled(cid, **f):
        if f.get('active_clones') == []:
            raise RuntimeError('server closed the connection unexpectedly')
        real(cid, **f)
    monkeypatch.setattr(world.db, 'update_chain', stalled)
    inc.run_incremental(4)
    locked = inc.proxy_lock(7).locked()
    if locked:
        inc.proxy_lock(7).release()                 # keep the other tests from waiting on it
    assert not locked
    assert world.db.runs[1]['status'] == 'ERROR' and 'connection reset' in world.db.runs[1]['message']
    assert not world.hc.snaps, 'the new anchor is removed as well'


def test_the_proxy_lock_is_released_once_on_the_no_change_path(world, monkeypatch):
    """An error after the lock was released by hand on the "no blocks changed" path released it a second time
    (RuntimeError, or releasing a lock another job had taken meanwhile)."""
    inc.run_incremental(4)
    monkeypatch.setattr(world.hc, 'snap_diff', lambda dev, a, b: [{'lower': 0, 'upper': 3}] if a == 0 else [])
    world.db.runs.clear(); world.db.start_run(4)
    real = world.db.update_run

    def failing(rid, **f):
        if f.get('status') == 'COMPLETE':
            raise RuntimeError('postgres stalled')
        real(rid, **f)
    monkeypatch.setattr(world.db, 'update_run', failing)
    inc.run_incremental(4)
    assert 'postgres stalled' in world.db.runs[1]['message'] and 'release' not in world.db.runs[1]['message']
    assert not inc.proxy_lock(7).locked()


def test_disk_images_are_not_capped_and_short_points_are_named():
    """A guest sees its disk rounded up to whole MiB; points written capped at the API capacity
    miss that end and are flagged."""
    assert inc.image_size({'type': 'VIRTIO_DISK', 'capacity': 100_000_000_000}) == 0, 'the clone decides'
    assert inc.image_size({'type': 'NVRAM', 'capacity': 540672}) == 540672
    assert inc.guest_size(100_000_000_000) == 100_000_595_968 and inc.guest_size(6 << 30) == 6 << 30
    definition = {'blockDevs': [{'uuid': 'd', 'type': 'VIRTIO_DISK', 'capacity': 100_000_000_000},
                                {'uuid': 'n', 'type': 'NVRAM', 'capacity': 540672}]}
    old = {'definition': definition, 'files': [{'uuid': 'd', 'size': 100_000_000_000}, {'uuid': 'n', 'size': 540672}]}
    assert inc.short_disks(old) == [{'uuid': 'd', 'image_size': 100_000_000_000, 'guest_size': 100_000_595_968}]
    new = dict(old, files=[{'uuid': 'd', 'size': 100_000_595_968}, {'uuid': 'n', 'size': 540672}])
    assert inc.short_disks(new) == [] and inc.short_disks({}) == []


# ------------------------------------------------------------------ a proxy on DHCP gets a new address
FP = 'ab' * 32
_MOVED_PROXY = {'id': 4, 'name': 'px', 'cluster_id': 'c', 'kind': 'remote', 'vm_uuid': 'pvm', 'token': 't',
                'url': 'https://172.16.0.65:8083', 'tls_fingerprint': FP, 'tls_verify': False}


class _AddrHC:
    def __init__(self, *addrs):
        self.addrs = list(addrs)
    def get_vm(self, uuid):
        assert uuid == 'pvm'
        return {'uuid': uuid, 'netDevs': [{'ipv4Addresses': ['127.0.0.1', '169.254.1.1'] + self.addrs}]}


def _relocate_db(monkeypatch):
    updates = []
    monkeypatch.setattr(inc, 'db', types.SimpleNamespace(update_proxy=lambda pid, **f: updates.append((pid, f))))
    return updates


def test_proxy_errors_say_whether_the_proxy_may_have_moved(monkeypatch):
    import ssl
    def eof(url, timeout=10):
        raise ssl.SSLEOFError('EOF')
    monkeypatch.setattr(pcm, 'certificate_fingerprint', eof)
    with pytest.raises(pcm.ProxyError) as e:
        pcm.ProxyClient('https://10.0.0.5:8083', 't', tls_fingerprint=FP).identity()
    assert e.value.kind == 'unreachable'
    monkeypatch.setattr(pcm, 'certificate_fingerprint', lambda url, timeout=10: 'cd' * 32)
    with pytest.raises(pcm.ProxyError) as e:
        pcm.ProxyClient('https://10.0.0.5:8083', 't', tls_fingerprint=FP).identity()
    assert e.value.kind == 'wrong_certificate', 'another device took the old address'


def test_only_a_pinned_proxy_registered_by_ip_is_followed():
    assert inc.relocatable(_MOVED_PROXY)
    assert not inc.relocatable({**_MOVED_PROXY, 'url': 'https://proxy.example.lan:8083'}), "DNS manages that address"
    assert not inc.relocatable({**_MOVED_PROXY, 'url': 'http://172.16.0.65:8083'})
    assert not inc.relocatable({**_MOVED_PROXY, 'tls_fingerprint': None}), 'no pin, nothing to prove it is the same proxy'
    assert not inc.relocatable({**_MOVED_PROXY, 'vm_uuid': None})
    assert not inc.relocatable({**_MOVED_PROXY, 'kind': 'local'})


def test_a_moved_proxy_is_followed_when_the_pin_matches(monkeypatch):
    updates = _relocate_db(monkeypatch)
    tried = []
    def factory(url):
        tried.append(url)
        class C:
            def identity(self):
                if url != 'https://172.16.0.80:8083':
                    raise pcm.ProxyError('fingerprint mismatch', kind='wrong_certificate')
                return {'version': '0.5.5'}
        return C()
    p = dict(_MOVED_PROXY)
    r = inc.relocate_proxy(p, _AddrHC('172.16.0.79', '172.16.0.80'), client_factory=factory)
    assert r['moved'] and r['from'] == 'https://172.16.0.65:8083' and r['to'] == 'https://172.16.0.80:8083'
    assert tried == ['https://172.16.0.79:8083', 'https://172.16.0.80:8083'], 'loopback and link-local are not tried'
    assert updates == [(4, {'url': 'https://172.16.0.80:8083', 'status': 'ok', 'status_detail': None})]
    assert p['url'] == 'https://172.16.0.80:8083', 'the caller works with the new address right away'


def test_a_proxy_is_not_moved_to_an_address_that_fails_the_pin(monkeypatch):
    updates = _relocate_db(monkeypatch)
    def factory(url):
        class C:
            def identity(self):
                raise pcm.ProxyError('certificate does not match the pinned one', kind='wrong_certificate')
        return C()
    r = inc.relocate_proxy(dict(_MOVED_PROXY), _AddrHC('172.16.0.80'), client_factory=factory)
    assert not r['moved'] and '172.16.0.80' in r['detail'] and 'pinned' in r['detail'] and updates == []


def test_relocation_explains_why_the_proxy_stayed(monkeypatch):
    _relocate_db(monkeypatch)
    never = lambda url: pytest.fail('nothing to try')
    assert 'guest agent' in inc.relocate_proxy(dict(_MOVED_PROXY), _AddrHC(), client_factory=never)['detail']
    assert 'still reports this address' in inc.relocate_proxy(dict(_MOVED_PROXY), _AddrHC('172.16.0.65'), client_factory=never)['detail']
    class Broken:
        def get_vm(self, uuid):
            raise hcm.HyperCoreError('login limit')
    assert 'login limit' in inc.relocate_proxy(dict(_MOVED_PROXY), Broken(), client_factory=never)['detail']


def test_probe_follows_a_moved_proxy(monkeypatch):
    p = dict(_MOVED_PROXY)
    updates = []
    monkeypatch.setattr(inc, 'db', types.SimpleNamespace(get_proxy=lambda pid, with_secret=False: dict(p),
                                                         update_proxy=lambda pid, **f: updates.append(f)))
    class Old:
        def identity(self):
            raise pcm.ProxyError('proxy unreachable at https://172.16.0.65:8083', kind='unreachable')
    monkeypatch.setattr(inc, 'proxy_client_for', lambda proxy: Old())
    monkeypatch.setattr(inc, 'relocate_proxy', lambda proxy, hc=None: {'moved': True, 'from': proxy['url'], 'to': 'https://172.16.0.80:8083',
                                                                      'identity': {'version': '0.5.5', 'macs': []}})
    r = inc.probe_proxy(4, hc=object())
    assert r['ok'] and r['moved'] == {'from': 'https://172.16.0.65:8083', 'to': 'https://172.16.0.80:8083'}
    assert updates[-1]['status'] == 'ok' and updates[-1]['version'] == '0.5.5'


def test_probe_reports_why_a_proxy_could_not_be_followed(monkeypatch):
    updates = []
    monkeypatch.setattr(inc, 'db', types.SimpleNamespace(get_proxy=lambda pid, with_secret=False: dict(_MOVED_PROXY),
                                                         update_proxy=lambda pid, **f: updates.append(f)))
    class Old:
        def identity(self):
            raise pcm.ProxyError('proxy unreachable at https://172.16.0.65:8083', kind='unreachable')
    monkeypatch.setattr(inc, 'proxy_client_for', lambda proxy: Old())
    monkeypatch.setattr(inc, 'relocate_proxy', lambda proxy, hc=None: {'moved': False, 'detail': 'its VM reports no IP address'})
    r = inc.probe_proxy(4)
    assert not r['ok'] and 'unreachable' in r['error'] and 'no IP address' in r['error']
    assert updates[-1]['status'] == 'error' and 'no IP address' in updates[-1]['status_detail']


def test_a_refused_token_is_not_a_move(monkeypatch):
    monkeypatch.setattr(inc, 'db', types.SimpleNamespace(get_proxy=lambda pid, with_secret=False: dict(_MOVED_PROXY),
                                                         update_proxy=lambda pid, **f: None))
    class Old:
        def identity(self):
            raise pcm.ProxyError('proxy rejected the token (401)')
    monkeypatch.setattr(inc, 'proxy_client_for', lambda proxy: Old())
    monkeypatch.setattr(inc, 'relocate_proxy', lambda *a, **k: pytest.fail('a 401 comes from the proxy at its address'))
    assert not inc.probe_proxy(4)['ok']


def test_work_goes_to_the_new_address_and_a_reachable_proxy_costs_no_lookup(monkeypatch):
    calls = []
    class Client:
        def __init__(self, url, token, **kw):
            self.url = url
        def health(self):
            calls.append(self.url)
            if self.url.endswith('.65:8083'):
                raise pcm.ProxyError('unreachable', kind='unreachable')
            return {'status': 'ok'}
    monkeypatch.setattr(inc, 'ProxyClient', Client)
    def relocate(proxy, hc=None):
        proxy['url'] = 'https://172.16.0.80:8083'
        return {'moved': True}
    monkeypatch.setattr(inc, 'relocate_proxy', relocate)
    assert inc.ensure_reachable(dict(_MOVED_PROXY))['url'] == 'https://172.16.0.80:8083'
    monkeypatch.setattr(inc, 'relocate_proxy', lambda *a, **k: pytest.fail('it answers, no HyperCore lookup'))
    assert inc.ensure_reachable({**_MOVED_PROXY, 'url': 'https://172.16.0.80:8083'})['url'] == 'https://172.16.0.80:8083'
    monkeypatch.setattr(inc, 'relocate_proxy', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('boom')))
    assert inc.ensure_reachable(dict(_MOVED_PROXY))['url'] == 'https://172.16.0.65:8083', 'a failed lookup never breaks the run'


def test_the_sweep_leaves_the_clones_of_a_running_backup_alone(world, monkeypatch):
    """Live 2026-11-21: the sweep two minutes after a restart deleted the clones of a backup that had just started."""
    hc = _CdHC(running=True)
    deleted = []
    monkeypatch.setattr(inc.jobs, 'client_for', lambda cid: hc)
    monkeypatch.setattr(inc, '_delete_clones', lambda h, uuids: deleted.extend(uuids))
    monkeypatch.setattr(world.db, 'chains_with_clones', lambda: [
        {'id': 1, 'cluster_id': 'c1', 'plan_id': 5, 'active_clones': ['busy-clone']},
        {'id': 2, 'cluster_id': 'c1', 'plan_id': 6, 'active_clones': ['left-behind']}], raising=False)
    monkeypatch.setattr(world.db, 'plan_run_active', lambda pid: pid == 5, raising=False)
    monkeypatch.setattr(world.db, 'update_chain', lambda *a, **k: None, raising=False)
    assert inc.sweep_cluster('c1')['clones'] == 1
    assert deleted == ['left-behind']


def test_a_failed_full_removes_its_partial_data_but_never_a_chain_with_points(world, monkeypatch):
    """Live 2026-11-21: two failed fulls of a 28 GB VM left their partial files on the share until it was full."""
    db = world.db
    empty = db.add_chain(db.plan, 9, 'Lab', 'Lab/w11_1.chain')
    good = db.add_chain(db.plan, 9, 'Lab', 'Lab/w11_0.chain')
    db.add_point(good, 0, 'full', 'base', {}, 4, 4 << 20, 1.0, [], {}, 1)
    runs = {1: {'id': 1, 'chain_id': empty}, 2: {'id': 2, 'chain_id': good}}
    monkeypatch.setattr(db, 'get_run', lambda rid: runs.get(rid), raising=False)
    updated = {}
    monkeypatch.setattr(db, 'update_chain', lambda cid, **f: updated.setdefault(cid, {}).update(f), raising=False)
    assert inc.discard_empty_chain(1) is True
    assert world.pc.jobs[-1] == ('delete_chain', {'target': {'uri': 'smb://nas/share', 'username': 'u', 'password': 'p'}, 'chain_dir': 'Lab/w11_1.chain'})
    assert updated[empty] == {'status': 'deleted'}
    n = len(world.pc.jobs)
    assert inc.discard_empty_chain(2) is False and len(world.pc.jobs) == n and good not in updated


def test_backup_progress_says_what_happens_after_the_copy():
    p = {'blocks_done': 28139, 'blocks_total': 28141, 'devices_done': 0, 'devices_total': 3}
    assert inc.backup_progress_text('full', p) == 'full: 28139/28141 MiB, device 1/3'
    assert inc.backup_progress_text('full', dict(p, phase='check')).endswith(': checking the image')
    assert inc.backup_progress_text('full', dict(p, phase='checksum', checksum_done=12 << 30, checksum_total=27 << 30)).endswith(
        ': checksum 12288/27648 MiB')


def test_backup_progress_feeds_the_two_colour_bar():
    p = {'blocks_done': 1200, 'blocks_total': 28141, 'devices_done': 0, 'devices_total': 3}
    assert inc.backup_progress(p) == {'phase': 'copy', 'device': 1, 'devices': 3, 'done': 1200, 'total': 28141}
    assert inc.backup_progress(dict(p, phase='check'))['total'] == 0, 'qemu-img check: no amount, a sliding bar'
    c = inc.backup_progress(dict(p, phase='checksum', checksum_done=5 << 30, checksum_total=27 << 30))
    assert (c['phase'], c['done'], c['total']) == ('checksum', 5120, 27648)


# ----------------------------------------------------------------------------- vulnerability scan in a backup run
def test_scanning_is_off_unless_the_folder_switched_it_on(world):
    inc.run_incremental(4)
    assert world.db.runs[1]['status'] == 'COMPLETE' and world.pc.requests == [] and not getattr(world.db, 'scans', [])
    assert 'inventory' not in world.db.runs[1]['message']


def test_a_backup_run_reads_the_inventory_from_its_own_clones(world):
    world.db.scan = {'enabled': True, 'time_limit_seconds': 120}
    inc.run_incremental(4)
    run = world.db.runs[1]
    assert run['status'] == 'COMPLETE', run
    kind, body = world.pc.jobs[0]
    disk_clone = next(d['clone_uuid'] for d in body['devices'] if d['type'] == 'VIRTIO_DISK')
    assert world.pc.requests == [('POST', '/mounts', {'devices': [disk_clone]}),        # disks only, no NVRAM
                                 ('GET', '/mounts/m1/inventory', {'seconds': 120}),     # the folder's limit reaches the proxy
                                 ('DELETE', '/mounts/m1', None)]
    scan = world.db.scans[0]
    assert scan['status'] == 'ok' and scan['source'] == 'backup' and scan['run_id'] == 1 and scan['inventory_id'] == 1
    assert scan['mount_id'] is None, 'unmount confirmed'
    assert 'inventory read: Ubuntu 24.04 LTS, 712 packages' in run['message']
    assert not world.hc.devices, 'clones detached after the scan'
    # the next run with the same inventory stores nothing new
    world.db.runs.clear(); world.db.start_run(4); inc.run_incremental(4)
    assert world.db.scans[1]['inventory_id'] == 1 and 'unchanged' in world.db.runs[1]['message']


def test_clones_stay_while_the_proxy_still_reads_them(world, monkeypatch):
    """A read must never outlive its disks: no confirmed unmount, no detach. The scan row lists them for the sweep."""
    world.db.scan = {'enabled': True, 'time_limit_seconds': 60}
    world.pc.delete_busy = 10 ** 6
    inc.run_incremental(4)
    run = world.db.runs[1]
    assert run['status'] == 'COMPLETE' and 'stay attached' in run['message'], run
    scan = world.db.scans[0]
    assert scan['mount_id'] == 'm1' and sorted(scan['leftover_clones']) == sorted(world.hc.devices)
    assert len(world.hc.devices) == 2 and world.db.chains[1]['active_clones'] == [], 'the scan row owns them, not the chain'


def test_a_scan_problem_never_fails_the_backup(world):
    world.db.scan = {'enabled': True, 'time_limit_seconds': 60}
    world.pc.inventory = inc.ProxyError('proxy returned 500: boom')
    inc.run_incremental(4)
    assert world.db.runs[1]['status'] == 'COMPLETE' and world.db.scans[0]['status'] == 'error'
    assert ('DELETE', '/mounts/m1', None) in world.pc.requests and not world.hc.devices
    world.db.runs.clear(); world.db.start_run(4)
    world.pc.mount = inc.ProxyError('proxy returned 422: locked', payload={'locked': [{'name': 'disk1-p3', 'kind': 'bitlocker'}]})
    inc.run_incremental(4)
    assert world.db.runs[1]['status'] == 'COMPLETE'
    assert world.db.scans[1]['status'] == 'not_scanned' and 'disk1-p3 (bitlocker)' in world.db.scans[1]['detail']


def test_an_old_proxy_or_an_unchanged_disk_reads_nothing(world, monkeypatch):
    world.db.scan = {'enabled': True, 'time_limit_seconds': 60}
    world.db.proxy_version = '0.6.5'
    inc.run_incremental(4)
    assert 'needs 0.7.0' in world.db.runs[1]['message'] and world.pc.requests == []
    world.db.proxy_version = '0.7.0'
    world.db.runs.clear(); world.db.start_run(4); inc.run_incremental(4)
    assert world.db.scans[0]['status'] == 'ok'
    monkeypatch.setattr(world.hc, 'snap_diff', lambda dev, a, b: [] if a else [{'lower': 0, 'upper': 3}])
    world.pc.requests.clear()
    world.db.runs.clear(); world.db.start_run(4); inc.run_incremental(4)
    assert 'No blocks changed' in world.db.runs[1]['message'] and world.pc.requests == []
    assert world.db.scans[1]['status'] == 'unchanged' and world.db.scans[1]['inventory_id'] == world.db.scans[0]['inventory_id']


# ----------------------------------------------------------------------------- vulnerability scan: scan snapshots
VS = inc.vulnscan


def _proxy(world):
    return world.db.get_proxy(7)


def test_a_scan_snapshot_reads_the_disks_and_leaves_nothing_behind(world):
    sid = VS.scan_with_snapshot('c1', world.hc.vm, _proxy(world), 90, world.hc)
    scan = world.db.scans[sid - 1]
    assert scan['status'] == 'ok' and scan['source'] == 'snapshot' and scan['inventory_id'] == 1, scan
    assert scan['tags'] == sorted({t for t in str(world.hc.vm.get('tags') or '').split(',') if t}), 'its HyperCore tags kept'
    snap = world.hc.calls[0]
    assert snap[0] == 'snapshot' and snap[1].startswith('hcm-scan-vm-1-')
    assert world.hc.snaps == {} and scan['snapshot_uuid'] is None, 'scan snapshot deleted'
    assert [c for c in world.hc.calls if c[0] == 'clone'] == [('clone', 'disk-1', 'proxy-vm', 'VIRTIO_DISK')], 'disks only'
    assert world.hc.devices == {} and scan['leftover_clones'] == [] and scan['mount_id'] is None
    assert ('GET', '/mounts/m1/inventory', {'seconds': 90}) in world.pc.requests


def test_a_scan_snapshot_is_crash_consistent_with_a_one_day_deadline(world):
    seen = {}
    real = world.hc.create_snapshot
    def create(vm, label, quiesce=True, retain_days=None):
        seen.update(quiesce=quiesce, retain_days=retain_days); return real(vm, label, quiesce, retain_days)
    world.hc.create_snapshot = create
    VS.scan_with_snapshot('c1', world.hc.vm, _proxy(world), 90, world.hc)
    assert seen == {'quiesce': False, 'retain_days': 1}


def test_an_unconfirmed_unmount_leaves_clones_and_snapshot_to_the_sweep(world, monkeypatch):
    world.pc.delete_busy = 10 ** 6
    sid = VS.scan_with_snapshot('c1', world.hc.vm, _proxy(world), 60, world.hc)
    scan = world.db.scans[sid - 1]
    assert scan['mount_id'] == 'm1' and len(scan['leftover_clones']) == 1 and scan['snapshot_uuid'] in world.hc.snaps
    assert len(world.hc.devices) == 1, 'still attached: the proxy holds the mount'
    assert VS.sweep() == 0, 'too soon: the proxy\'s own idle unmount comes first'
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    assert VS.sweep(later) == 0 and len(world.hc.devices) == 1, 'still held: still attached'
    world.pc.delete_busy = 0
    assert VS.sweep(later) == 1
    scan = world.db.scans[sid - 1]
    assert world.hc.devices == {} and world.hc.snaps == {}
    assert scan['mount_id'] is None and scan['leftover_clones'] == [] and scan['snapshot_uuid'] is None


def test_a_busy_vm_is_left_for_a_later_tick(world):
    lock = inc.vm_lock('c1', 'vm-1')
    with lock:
        assert VS.scan_with_snapshot('c1', world.hc.vm, _proxy(world), 60, world.hc) is None
    assert not getattr(world.db, 'scans', []) and world.hc.calls == []


def test_a_scan_cut_off_by_a_restart_is_closed_by_the_sweep(world):
    sid = world.db.start_scan('c1', 'vm-1', 'exptest', 'snapshot', None, 7)
    world.db.update_scan(sid, snapshot_uuid='snap-x')
    world.hc.snaps['snap-x'] = {'uuid': 'snap-x', 'state': 'CREATED'}
    VS.sweep(datetime.now(timezone.utc) + timedelta(hours=1))
    scan = world.db.scans[sid - 1]
    assert scan['status'] == 'error' and 'interrupted' in scan['detail'] and scan['snapshot_uuid'] is None
    assert 'snap-x' not in world.hc.snaps


def test_which_vms_are_due_for_a_scan_snapshot():
    now = datetime(2026, 12, 16, 2, 0, tzinfo=timezone.utc)
    vms = [{'uuid': u, 'name': u, 'tags': t} for u, t in
           (('fresh', ''), ('stale', ''), ('never', ''), ('tried', ''), ('proxy', 'hcm-proxy,x'), ('older', ''))]
    last = {('c1', 'fresh'): {'read': now - timedelta(days=2), 'tried': now - timedelta(days=2)},
            ('c1', 'stale'): {'read': now - timedelta(days=9), 'tried': now - timedelta(days=9)},
            ('c1', 'older'): {'read': now - timedelta(days=30), 'tried': now - timedelta(days=30)},
            ('c1', 'tried'): {'read': None, 'tried': now - timedelta(hours=3)}}
    assert [v['uuid'] for v in VS.due_vms(vms, last, 'c1', 7, now)] == ['never', 'older', 'stale']


def test_the_tick_keeps_to_the_folder_hours_and_gives_way_to_backups(world, monkeypatch):
    world.db.scan = {'enabled': True, 'max_age_days': 7, 'hours_from': '01:00', 'hours_until': '06:00', 'time_limit_seconds': 60}
    world.db.scan_settings = lambda f: dict(world.db.scan)
    world.db.scan_folders = lambda: [None]
    clusters = [{'cluster_id': 'c1', 'role': 'production', 'timezone': 'UTC'}, {'cluster_id': 'dr1', 'role': 'dr', 'timezone': 'UTC'}]
    world.db.folder_clusters = lambda f: clusters
    world.db.last_scans = lambda cids: {}
    world.hc.list_vms_full = lambda: [world.hc.vm, {'uuid': 'px', 'name': 'proxy', 'tags': 'hcm-proxy'}]
    scanned = []
    fake_scan = lambda cid, vm, proxy, seconds, hc: scanned.append((cid, vm['uuid'], seconds))
    monkeypatch.setattr(VS.verifier, 'backup_busy', lambda cids, f, now: None)
    at = lambda h: datetime(2026, 12, 16, h, 0, tzinfo=timezone.utc)
    assert VS.tick(at(12), fake_scan) == 0, 'outside the hours'
    monkeypatch.setattr(VS.verifier, 'backup_busy', lambda cids, f, now: 'a backup is running')
    assert VS.tick(at(2), fake_scan) == 0, 'backups first'
    monkeypatch.setattr(VS.verifier, 'backup_busy', lambda cids, f, now: None)
    assert VS.tick(at(2), fake_scan) == 1 and scanned == [('c1', 'vm-1', 60)], 'the DR cluster and the proxy VM are left out'
    world.db.proxy_version = '0.6.5'
    scanned.clear()
    assert VS.tick(at(2), fake_scan) == 0 and scanned == [], 'no proxy that can scan'
    world.db.proxy_version = '0.7.0'
    world.db.scan['max_age_days'] = 0
    assert VS.tick(at(2), fake_scan) == 0, 'max age 0: no scan snapshots, backups only'


# ----------------------------------------------------------------------------- stored keys (proxy 0.8.0 key store)
def test_only_a_proxy_vm_with_a_key_store_is_asked_to_use_stored_keys(world):
    assert not VS.proxy_has_keys({'version': '0.8.0', 'capabilities': {'keystore': False}}), 'the built-in proxy'
    assert not VS.proxy_has_keys({'version': '0.7.1', 'capabilities': {'keystore': True}})
    VS.scan_with_snapshot('c1', world.hc.vm, _proxy(world), 90, world.hc)
    assert 'stored_keys_vm' not in world.pc.requests[0][2]
    world.pc.requests.clear()
    keyed = dict(_proxy(world), version='0.8.0', capabilities={'keystore': True})
    VS.scan_with_snapshot('c1', world.hc.vm, keyed, 90, world.hc)
    assert world.pc.requests[0][:2] == ('POST', '/mounts') and world.pc.requests[0][2]['stored_keys_vm'] == 'vm-1'


def test_an_encrypted_vm_is_left_to_a_proxy_with_keys_instead_of_read_locked_by_every_backup(world):
    world.db.scan = {'enabled': True, 'time_limit_seconds': 120}
    world.db.last_scans = lambda cids: {('c1', 'vm-1'): {'locked': True}}
    key_proxy = {'id': 8, 'vm_uuid': 'kp', 'version': '0.8.0', 'capabilities': {'keystore': True}}
    world.db.get_proxies = lambda cid, enabled_only=False: [{'id': 7, 'vm_uuid': 'proxy-vm', 'version': '0.7.0'}, key_proxy]
    inc.run_incremental(4)
    assert world.db.runs[1]['status'] == 'COMPLETE' and world.pc.requests == [], 'no locked read in the backup'
    world.db.get_proxies = lambda cid, enabled_only=False: [{'id': 7, 'vm_uuid': 'proxy-vm', 'version': '0.7.0'}]
    world.db.runs.clear(); world.db.start_run(4); inc.run_incremental(4)
    assert world.pc.requests[0][:2] == ('POST', '/mounts'), 'no proxy with keys: the backup still tries (and reports it locked)'


def test_the_tick_gives_an_encrypted_vm_to_a_proxy_with_keys(world, monkeypatch):
    world.db.scan = {'enabled': True, 'max_age_days': 7, 'hours_from': '00:00', 'hours_until': '23:59', 'time_limit_seconds': 60}
    world.db.scan_settings = lambda f: dict(world.db.scan)
    world.db.scan_folders = lambda: [None]
    world.db.folder_clusters = lambda f: [{'cluster_id': 'c1', 'role': 'production', 'timezone': 'UTC'}]
    plain = {'id': 7, 'vm_uuid': 'proxy-vm', 'version': '0.7.0'}
    keyed = {'id': 8, 'vm_uuid': 'kp', 'version': '0.8.0', 'capabilities': {'keystore': True}}
    world.db.get_proxies = lambda cid, enabled_only=False: [plain, keyed]
    world.db.get_proxy = lambda pid, with_secret=False: plain if pid == 7 else keyed
    monkeypatch.setattr(VS.incremental, 'ensure_reachable', lambda p: p)
    monkeypatch.setattr(VS.verifier, 'backup_busy', lambda cids, f, now: None)
    world.hc.list_vms_full = lambda: [world.hc.vm, {'uuid': 'vm-2', 'name': 'plain'}]
    world.db.last_scans = lambda cids: {('c1', 'vm-1'): {'locked': True}}
    used = []
    at = datetime(2026, 12, 16, 2, 0, tzinfo=timezone.utc)
    with VS.incremental.proxy_lock(8):                     # the proxy with keys is busy
        VS.tick(at, lambda cid, vm, proxy, s, hc: used.append((vm['uuid'], proxy['id'])))
    assert used == [('vm-2', 7)], 'the encrypted VM waits for the proxy with keys; the other VM goes ahead'
    used.clear()
    VS.tick(at, lambda cid, vm, proxy, s, hc: used.append((vm['uuid'], proxy['id'])))
    assert used[0] == ('vm-1', 8), 'proxies with a key store come first'


# ----------------------------------------------------------------------------- mitigation checks the proxy answers (0.8.0)
REG = {'kind': 'registry_value', 'key': r'HKLM\SYSTEM\CurrentControlSet\Services\Spooler', 'value': 'Start', 'op': 'equals', 'expect': '4'}
CFG_LINE = {'kind': 'config_line', 'path': '/etc/ssh/sshd_config', 'text': 'PermitRootLogin no', 'op': 'present'}


def test_registry_and_config_checks_go_to_a_new_proxy_only_and_their_answers_are_kept(world):
    world.db.mitigation_checks = [REG, CFG_LINE, {'kind': 'absent', 'name': 'telnetd'}, REG]
    VS.scan_with_snapshot('c1', world.hc.vm, _proxy(world), 90, world.hc)
    inv = [r for r in world.pc.requests if r[1].endswith('/inventory')][0]
    assert inv[0] == 'GET' or 'checks' not in (inv[2] or {}), 'a 0.7 proxy is not sent checks it does not know'
    world.pc.requests.clear()
    new = dict(_proxy(world), version='0.8.0')
    k1, k2 = VS.mitigations.check_key(REG), VS.mitigations.check_key(CFG_LINE)
    world.pc.inventory = dict(world.pc.inventory, checks={k1: {'holds': True, 'detail': 'Start = 4'}, k2: {'holds': None, 'detail': 'no Linux system read'}})
    sid = VS.scan_with_snapshot('c1', world.hc.vm, new, 90, world.hc)
    inv = [r for r in world.pc.requests if r[1].endswith('/inventory')][0]
    assert inv[0] == 'POST' and sorted(c['id'] for c in inv[2]['checks']) == sorted([k1, k2]), 'once each, inventory kinds stay home'
    scan = world.db.scans[sid - 1]
    assert scan['check_results'][k1]['holds'] is True and 'checks' not in str(scan.get('inventory_id'))
    assert 'checks' not in world.db.inventories[list(world.db.inventories)[-1]][1], 'answers are kept apart from the inventory'


def test_an_unchanged_disk_reads_again_when_a_check_has_no_answer_yet(world, monkeypatch):
    world.db.scan = {'enabled': True, 'time_limit_seconds': 60}
    world.db.proxy_version = '0.8.0'
    inc.run_incremental(4)
    assert world.db.scans[0]['status'] == 'ok'
    monkeypatch.setattr(world.hc, 'snap_diff', lambda dev, a, b: [] if a else [{'lower': 0, 'upper': 3}])
    world.db.mitigation_checks = [REG]
    k = VS.mitigations.check_key(REG)
    world.pc.inventory = dict(world.pc.inventory, checks={k: {'holds': False, 'detail': 'Start = 3'}})
    world.pc.requests.clear()
    world.db.runs.clear(); world.db.start_run(4); inc.run_incremental(4)
    assert any(r[1].endswith('/inventory') for r in world.pc.requests), 'a new check: the disks are read although no block changed'
    assert world.db.scans[1]['check_results'] == {k: {'holds': False, 'detail': 'Start = 3'}}
    world.pc.requests.clear()
    world.db.runs.clear(); world.db.start_run(4); inc.run_incremental(4)
    assert world.pc.requests == [] and world.db.scans[2]['status'] == 'unchanged'
    assert world.db.scans[2]['check_results'] == world.db.scans[1]['check_results'], 'the answers carried over with the inventory'
