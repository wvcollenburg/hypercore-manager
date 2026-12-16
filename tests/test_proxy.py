"""proxy/ — the backup proxy's pure parts and its job API, without root, nbd, qemu or a share.

proxy/ reuses module names other services have (config, api, jobs, log), so it is imported in
isolation the same way backup/ is: proxy/ first on sys.path for the import only, clashing names
purged from sys.modules before and after.
"""
import importlib
import json
import os
import random
import shutil
import sys
import types

import pytest

_PROXY = os.path.join(os.path.dirname(__file__), '..', 'proxy')
_CLASH = ('config', 'devices', 'copier', 'images', 'targets', 'manifest', 'identity', 'jobs', 'api', 'mounts', 'regf', 'inventory', 'bench', 'support', 'keystore', 'checks', 'log')


def _import():
    saved = {n: sys.modules.pop(n) for n in _CLASH if n in sys.modules}
    sys.path.insert(0, _PROXY)
    try:
        mods = {n: importlib.import_module(n) for n in _CLASH if n != 'log'}
    finally:
        sys.path.remove(_PROXY)
        for n in _CLASH:
            sys.modules.pop(n, None)
        sys.modules.update(saved)
    return types.SimpleNamespace(**mods)


P = _import()
MiB = 1 << 20


# ----------------------------------------------------------------------------- targets
def test_parse_smb_and_nfs_uris():
    t = P.targets.parse_uri('smb://nas.example/backups/hypercore/tenant%20a')
    assert (t.scheme, t.host, t.share, t.subpath) == ('smb', 'nas.example', 'backups', 'hypercore/tenant a')
    n = P.targets.parse_uri('nfs://nas.example/export/hcm')
    assert (n.scheme, n.host, n.share, n.subpath) == ('nfs', 'nas.example', 'export/hcm', '')
    with pytest.raises(ValueError):
        P.targets.parse_uri('ftp://nas/x')
    with pytest.raises(ValueError):
        P.targets.parse_uri('smb://nas')


def test_mount_commands():
    t = P.targets.parse_uri('smb://nas/share/sub')
    cmd = P.targets.build_mount_cmd(t, '/mnt/x', '/tmp/cred')
    assert cmd[:4] == ['mount', '-t', 'cifs', '//nas/share'] and 'credentials=/tmp/cred' in cmd[-1]
    assert 'vers=' not in cmd[-1], 'the dialect is negotiated, not pinned (an SMB 3.1.1-only Samba refuses vers=3.0)'
    assert 'sec=none' not in cmd[-1]
    g = P.targets.build_mount_cmd(t, '/mnt/x', None)[-1]
    assert g.startswith('guest,sec=none,'), 'a guest share is a null session'
    n = P.targets.parse_uri('nfs://nas/export/hcm')
    assert P.targets.build_mount_cmd(n, '/mnt/y')[:5] == ['mount', '-t', 'nfs', 'nas:/export/hcm', '/mnt/y']


def test_smb_username_forms():
    assert P.targets.smb_username('user@corp.example') == 'corp.example\\user'
    assert P.targets.smb_username('CORP/user') == 'CORP\\user'
    assert P.targets.smb_username('CORP\\user') == 'CORP\\user'
    assert P.targets.smb_username(None) is None


def test_mounter_refcounts_and_writes_credentials_once(tmp_path):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if cmd[0] == 'mount':
            cred = [o for o in cmd[-1].split(',') if o.startswith('credentials=')][0].split('=', 1)[1]
            text = open(cred).read()
            assert 'username=user' in text and 'domain=corp' in text and 'password=pw' in text
            os.makedirs(cmd[4], exist_ok=True)
        return types.SimpleNamespace(returncode=0, stdout='', stderr='')

    m = P.targets.Mounter(str(tmp_path), run=fake_run)
    p1 = m.acquire('smb://nas/share/tenant', 'user@corp', 'pw')
    p2 = m.acquire('smb://nas/share/other', 'user@corp', 'pw')
    assert p1.endswith('/tenant') and p2.endswith('/other') and os.path.isdir(p1)
    assert len([c for c in calls if c[0] == 'mount']) == 1, 'same share mounted once'
    assert not [f for f in os.listdir(tmp_path) if f.startswith('cred-')], 'credentials file removed after mount'
    m.release('smb://nas/share/tenant'); m.release('smb://nas/share/other')


def test_mounter_reports_mount_failure(tmp_path):
    def failing(cmd, **kw):
        return types.SimpleNamespace(returncode=32, stdout='', stderr='mount error(13): Permission denied')
    m = P.targets.Mounter(str(tmp_path), run=failing)
    with pytest.raises(RuntimeError, match='Permission denied'):
        m.acquire('smb://nas/share', 'u', 'p')


# ----------------------------------------------------------------------------- copier / devices
def _random_file(path, mib, seed):
    rnd = random.Random(seed)
    with open(path, 'wb') as fh:
        for _ in range(mib):
            fh.write(rnd.randbytes(MiB) if hasattr(rnd, 'randbytes') else bytes(rnd.getrandbits(8) for _ in range(MiB)))


def test_copy_intervals_copies_mapped_blocks_and_zeroes_holes(tmp_path):
    src, dst = str(tmp_path / 'src'), str(tmp_path / 'dst')
    _random_file(src, 8, 1)
    with open(dst, 'wb') as fh:
        fh.write(b'\xff' * 8 * MiB)                         # pre-existing content must survive outside the map
    ivs = [{'lower': 1, 'upper': 2}, {'lower': 5, 'upper': 5, 'differentHow': 'TO_IS_HOLE'}, {'lower': 7, 'upper': 7}]
    written = P.copier.copy_intervals(src, dst, ivs, writers=3)
    assert written == 4 * MiB
    s, d = open(src, 'rb').read(), open(dst, 'rb').read()
    for blk in (1, 2, 7):
        assert d[blk * MiB:(blk + 1) * MiB] == s[blk * MiB:(blk + 1) * MiB]
    assert d[5 * MiB:6 * MiB] == bytes(MiB)
    for blk in (0, 3, 4, 6):
        assert d[blk * MiB:(blk + 1) * MiB] == b'\xff' * MiB


def test_copy_intervals_cancels(tmp_path):
    src, dst = str(tmp_path / 'src'), str(tmp_path / 'dst')
    _random_file(src, 4, 2); open(dst, 'wb').truncate(4 * MiB)
    with pytest.raises(RuntimeError, match='cancelled'):
        P.copier.copy_intervals(src, dst, [{'lower': 0, 'upper': 3}], writers=1, cancelled=lambda: True)


def test_device_helpers(tmp_path):
    dev = tmp_path / 'dev' / 'disk' / 'by-id'
    dev.mkdir(parents=True)
    u = 'abcdef12-0000-0000-0000-000000000000'
    assert P.devices.by_id_path(u, str(tmp_path / 'dev')).endswith('/disk/by-id/virtio-abcdef12')
    with pytest.raises(TimeoutError):
        P.devices.wait_for_device(u, timeout=0.3, dev_dir=str(tmp_path / 'dev'), poll=0.1)
    (dev / 'virtio-abcdef12').write_bytes(b'\0' * 3 * MiB)
    assert P.devices.wait_for_device(u, timeout=1, dev_dir=str(tmp_path / 'dev'), poll=0.1).endswith('virtio-abcdef12')
    assert P.devices.device_size(str(dev / 'virtio-abcdef12')) == 3 * MiB
    assert P.devices.is_read_only(str(dev / 'virtio-abcdef12')) is None


# ----------------------------------------------------------------------------- manifest / identity
def test_manifest_names_and_verify(tmp_path):
    assert P.manifest.point_dirname('full', 0) == 'base'
    assert P.manifest.point_dirname('delta', 3) == 'delta-0003'
    assert P.manifest.point_dirname('full', 14) == 'full-0014'
    assert P.manifest.chain_dirname('My VM (prod)', '3cf115a9-1111-4111-8111-111111111111') == 'My_VM__prod__3cf115a9.chain'
    pd = tmp_path / 'base'; pd.mkdir()
    (pd / 'x.qcow2').write_bytes(b'abc')
    P.manifest.write_json(str(pd / 'manifest.json'), {'devices': [{'file': 'x.qcow2', 'sha256': P.manifest.sha256_file(str(pd / 'x.qcow2'))}]})
    assert P.manifest.verify_point(str(pd)) == {'ok': True, 'checked': 1, 'mismatches': [], 'bytes': 3}
    (pd / 'x.qcow2').write_bytes(b'abd')
    assert P.manifest.verify_point(str(pd))['mismatches'] == ['x.qcow2: checksum differs']


def test_identity_reads_host_macs(tmp_path):
    for n, mac in (('enp3s0', '02:00:5e:4b:5c:5e'), ('lo', '00:00:00:00:00:00'), ('docker0', '02:42:ac:11:00:02'), ('veth1', '12:34:56:78:9a:bc')):
        (tmp_path / n).mkdir(); (tmp_path / n / 'address').write_text(mac + '\n')
    assert P.identity.host_macs(str(tmp_path)) == [{'ifname': 'enp3s0', 'mac': '02:00:5E:4B:5C:5E'}]
    assert P.identity.host_macs(str(tmp_path / 'nope')) == []


# ----------------------------------------------------------------------------- job engine + API (file backend)
class _FakeMounter:
    """Pretends every target is already mounted under <root>/<key>."""
    def __init__(self, root):
        self.root = root; self.acquired = []; self.released = []

    def acquire(self, uri, username, password):
        t = P.targets.parse_uri(uri); p = os.path.join(self.root, t.key, t.subpath)
        os.makedirs(p, exist_ok=True); self.acquired.append(uri); return p

    def release(self, uri):
        self.released.append(uri)


@pytest.fixture
def stack(tmp_path):
    dev = tmp_path / 'dev' / 'disk' / 'by-id'; dev.mkdir(parents=True)
    cfg = P.config.Config(api_token='t0k', data_dir=str(tmp_path / 'data'), dev_dir=str(tmp_path / 'dev'),
                          host_net=str(tmp_path / 'net'), device_wait_seconds=2, writers=2, concurrency=1, backend='file')
    mounter = _FakeMounter(str(tmp_path / 'targets'))
    engine = P.jobs.Engine(cfg, P.images.FileBackend(), mounter)
    app = P.api.create_app(cfg, engine)
    return types.SimpleNamespace(cfg=cfg, engine=engine, mounter=mounter, client=app.test_client(), dev=dev, tmp=tmp_path)


def _wait(stack, job_id, timeout=20):
    import time
    t0 = time.time()
    while time.time() - t0 < timeout:
        j = stack.client.get(f'/jobs/{job_id}', headers={'Authorization': 'Bearer t0k'}).get_json()
        if j['state'] in ('done', 'failed', 'cancelled'):
            return j
        time.sleep(0.05)
    raise AssertionError('job did not finish')


def test_api_requires_token_and_validates(stack):
    assert stack.client.get('/identity').status_code == 401
    assert stack.client.get('/health').status_code == 200
    r = stack.client.post('/jobs/backup', json={'target': {'uri': 'smb://nas/s'}}, headers={'Authorization': 'Bearer t0k'})
    assert r.status_code == 400 and 'missing fields' in r.get_json()['error']
    assert stack.client.post('/jobs/teleport', json={}, headers={'Authorization': 'Bearer t0k'}).status_code == 404
    ident = stack.client.get('/identity', headers={'Authorization': 'Bearer t0k'}).get_json()
    assert ident['service'] == 'hcm-proxy' and ident['backend'] == 'file' and 'backup' in ident['capabilities']['jobs']


def test_the_bearer_token_is_compared_in_constant_time(stack, monkeypatch):
    seen = []
    real = P.api.hmac.compare_digest
    monkeypatch.setattr(P.api.hmac, 'compare_digest', lambda a, b: seen.append((a, b)) or real(a, b))
    assert stack.client.get('/identity', headers={'Authorization': 'Bearer t0x'}).status_code == 401
    assert stack.client.get('/identity', headers={'Authorization': 'Bearer t0k€'}).status_code == 401
    assert stack.client.get('/identity', headers={'Authorization': 'Bearer t0k'}).status_code == 200
    assert seen and seen[-1] == (b't0k', b't0k')


def test_backup_full_then_delta_then_flatten_verify_sweep(stack):
    H = {'Authorization': 'Bearer t0k'}
    disk = 'd0dd5d2c-9c7a-44ec-b6bc-d4ce06bb204d'; nvram = 'a26166e5-ddf9-4665-83f8-e6dd5254019a'
    clone_a, clone_n = 'aaaa1111-0000-0000-0000-000000000000', 'bbbb2222-0000-0000-0000-000000000000'
    # snapshot A of a 6 MiB disk: blocks 0,1,4 allocated
    src_a = stack.dev / 'virtio-aaaa1111'; _random_file(str(src_a), 6, 10)
    (stack.dev / 'virtio-bbbb2222').write_bytes(b'N' * MiB)
    full_map = [{'lower': 0, 'upper': 1}, {'lower': 4, 'upper': 4}]
    req = {'target': {'uri': 'smb://nas/share/hcm', 'username': 'u', 'password': 'p'}, 'folder': 'Amsterdam',
           'vm': {'uuid': '3cf115a9-1111-4111-8111-111111111111', 'name': 'exptest'},
           'point': {'kind': 'full', 'seq': 0}, 'plan_id': 4, 'run_id': 20,
           'devices': [{'uuid': disk, 'type': 'VIRTIO_DISK', 'clone_uuid': clone_a, 'size': 6 * MiB, 'map': full_map},
                       {'uuid': nvram, 'type': 'NVRAM', 'clone_uuid': clone_n, 'size': MiB, 'map': [{'lower': 0, 'upper': 0}]}],
           'definition': {'name': 'exptest', 'mem': 4294967296, 'netDevs': [{'macAddress': '02:00:5E:4B:5C:5E'}]}}
    jid = stack.client.post('/jobs/backup', json=req, headers=H).get_json()['id']
    j = _wait(stack, jid)
    assert j['state'] == 'done', j
    chain = os.path.join(stack.mounter.acquired and stack.mounter.root, P.targets.parse_uri(req['target']['uri']).key, 'hcm', 'Amsterdam', 'exptest_3cf115a9.chain')
    assert os.path.isdir(os.path.join(chain, 'base'))
    base_img = os.path.join(chain, 'base', f'{disk}.qcow2')
    assert os.path.getsize(base_img) == 6 * MiB and os.path.exists(os.path.join(chain, 'base', f'nvram-{nvram}.qcow2'))
    pm = json.load(open(os.path.join(chain, 'base', 'manifest.json')))
    assert pm['definition']['netDevs'][0]['macAddress'] == '02:00:5E:4B:5C:5E' and pm['devices'][0]['blocks'] == 3
    assert j['result']['bytes_written'] == 4 * MiB and stack.mounter.released == [req['target']['uri']]
    a = open(str(src_a), 'rb').read(); b = open(base_img, 'rb').read()
    assert b[:2 * MiB] == a[:2 * MiB] and b[4 * MiB:5 * MiB] == a[4 * MiB:5 * MiB] and b[2 * MiB:4 * MiB] == bytes(2 * MiB)
    # a second full at the same seq is refused
    j2 = _wait(stack, stack.client.post('/jobs/backup', json=req, headers=H).get_json()['id'])
    assert j2['state'] == 'failed' and 'already exists' in j2['error']
    # snapshot B: block 1 changed, block 4 became a hole, block 5 new
    src_b = stack.dev / 'virtio-cccc3333'; _random_file(str(src_b), 6, 11)
    delta_map = [{'lower': 1, 'upper': 1}, {'lower': 4, 'upper': 4, 'differentHow': 'TO_IS_HOLE'}, {'lower': 5, 'upper': 5}]
    req2 = dict(req, point={'kind': 'delta', 'seq': 1, 'previous_seq': 0}, run_id=21,
                devices=[{'uuid': disk, 'type': 'VIRTIO_DISK', 'clone_uuid': 'cccc3333-0000-0000-0000-000000000000', 'size': 6 * MiB, 'map': delta_map},
                         {'uuid': nvram, 'type': 'NVRAM', 'clone_uuid': clone_n, 'size': MiB, 'map': [{'lower': 0, 'upper': 0}]}])
    j3 = _wait(stack, stack.client.post('/jobs/backup', json=req2, headers=H).get_json()['id'])
    assert j3['state'] == 'done', j3
    delta_img = os.path.join(chain, 'delta-0001', f'{disk}.qcow2'); d = open(delta_img, 'rb').read(); bb = open(str(src_b), 'rb').read()
    assert d[:MiB] == a[:MiB], 'unchanged block comes from the base'
    assert d[MiB:2 * MiB] == bb[MiB:2 * MiB] and d[5 * MiB:6 * MiB] == bb[5 * MiB:6 * MiB] and d[4 * MiB:5 * MiB] == bytes(MiB)
    ch = json.load(open(os.path.join(chain, 'chain.json')))
    assert [p['dir'] for p in ch['points']] == ['base', 'delta-0001'] and ch['vm']['name'] == 'exptest'
    # verify both points, flatten the delta into a restore dir with new file names + definition
    rel_chain = os.path.join('Amsterdam', 'exptest_3cf115a9.chain')
    v = _wait(stack, stack.client.post('/jobs/verify', json={'target': req['target'], 'chain_dir': rel_chain}, headers=H).get_json()['id'])
    assert v['state'] == 'done' and v['result']['ok'] and set(v['result']['points']) == {'base', 'delta-0001'}
    f = _wait(stack, stack.client.post('/jobs/flatten', json={'target': req['target'], 'chain_dir': rel_chain, 'seq': 1, 'out_dir': 'Amsterdam/_restore/exptest_x',
                                                              'files': {disk: 'newuuid.qcow2'}, 'definition_xml': '<domain/>', 'definition_name': 'exptest_x.xml'}, headers=H).get_json()['id'])
    assert f['state'] == 'done', f
    out = os.path.join(os.path.dirname(chain), '_restore', 'exptest_x')
    assert sorted(os.listdir(out)) == sorted(['newuuid.qcow2', f'nvram-{nvram}.qcow2', 'exptest_x.xml'])
    assert open(os.path.join(out, 'newuuid.qcow2'), 'rb').read() == d and f['result']['definition']['name'] == 'exptest'
    # sweep removes restore dirs older than the limit only
    os.utime(out, (0, 0))
    s = _wait(stack, stack.client.post('/jobs/sweep', json={'target': req['target'], 'folder': 'Amsterdam', 'older_than_hours': 1}, headers=H).get_json()['id'])
    assert s['result']['removed'] == ['exptest_x'] and not os.path.exists(out)
    # job state survived as json on disk
    assert os.path.exists(os.path.join(stack.cfg.data_dir, 'jobs', f'{jid}.json'))
    assert stack.client.get('/jobs', headers=H).get_json()[0]['id'] == s['id']


def test_backup_fails_cleanly_when_device_never_appears(stack):
    H = {'Authorization': 'Bearer t0k'}
    req = {'target': {'uri': 'nfs://nas/export'}, 'folder': 'F', 'vm': {'uuid': 'u' * 36, 'name': 'v'}, 'point': {'kind': 'full', 'seq': 0},
           'devices': [{'uuid': 'd' * 36, 'type': 'VIRTIO_DISK', 'clone_uuid': 'ffffffff-0000-0000-0000-000000000000', 'size': MiB, 'map': [{'lower': 0, 'upper': 0}]}]}
    j = _wait(stack, stack.client.post('/jobs/backup', json=req, headers=H).get_json()['id'])
    assert j['state'] == 'failed' and 'did not appear' in j['error'] and stack.mounter.released == ['nfs://nas/export']


def test_block_devices_are_written_with_o_direct(tmp_path, monkeypatch):
    """The first live run OOM-killed the proxy VM through dirty nbd pages; block devices get O_DIRECT, files do not."""
    import stat as _stat
    f = tmp_path / 'plain'; f.write_bytes(b'x')
    opened = []
    real_open = os.open

    def spy_open(path, flags, *a):
        opened.append((path, flags)); return real_open(path, flags & ~getattr(os, 'O_DIRECT', 0), *a)
    monkeypatch.setattr(P.copier.os, 'open', spy_open)
    os.close(P.copier._open_write(str(f)))
    assert not (opened[-1][1] & getattr(os, 'O_DIRECT', 0x4000))
    monkeypatch.setattr(P.copier, '_is_block_device', lambda p: True)
    if not hasattr(os, 'O_DIRECT'):
        monkeypatch.setattr(P.copier.os, 'O_DIRECT', 0x4000, raising=False)
    os.close(P.copier._open_write(str(f)))
    assert opened[-1][1] & P.copier.os.O_DIRECT


def test_prune_commits_forward_and_delete_chain(stack):
    """Three points on files; prune to keep seq >= 2: base ends up holding point 2's content, delta-0002 is gone."""
    H = {'Authorization': 'Bearer t0k'}
    disk = 'd0dd5d2c-9c7a-44ec-b6bc-d4ce06bb204d'
    srcs = []
    for i, seed in enumerate((21, 22, 23)):
        cu = f'{i:08d}-0000-0000-0000-000000000000'; p = stack.dev / f'virtio-{cu[:8]}'; _random_file(str(p), 3, seed); srcs.append((cu, str(p)))
    tgt = {'uri': 'smb://nas/share/hcm'}
    base_req = {'target': tgt, 'folder': 'F', 'vm': {'uuid': 'vm-1', 'name': 'v'}}
    for i, (cu, _) in enumerate(srcs):
        point = {'kind': 'full', 'seq': 0} if i == 0 else {'kind': 'delta', 'seq': i, 'previous_seq': i - 1}
        req = dict(base_req, point=point, devices=[{'uuid': disk, 'type': 'VIRTIO_DISK', 'clone_uuid': cu, 'size': 3 * MiB, 'map': [{'lower': 0, 'upper': 2}]}])
        j = _wait(stack, stack.client.post('/jobs/backup', json=req, headers=H).get_json()['id']); assert j['state'] == 'done', j
    chain = os.path.join(stack.mounter.root, P.targets.parse_uri(tgt['uri']).key, 'hcm', 'F', 'v_vm-1.chain')
    assert sorted(os.listdir(chain)) == ['base', 'chain.json', 'delta-0001', 'delta-0002']
    j = _wait(stack, stack.client.post('/jobs/prune', json={'target': tgt, 'chain_dir': 'F/v_vm-1.chain', 'keep_min_seq': 2}, headers=H).get_json()['id'])
    assert j['state'] == 'done', j
    assert j['result'] == {'dirs': {'2': 'base'}, 'dropped': 2}
    assert sorted(os.listdir(chain)) == ['base', 'chain.json']
    assert open(os.path.join(chain, 'base', f'{disk}.qcow2'), 'rb').read() == open(srcs[2][1], 'rb').read(), 'base now holds point 2'
    ch = json.load(open(os.path.join(chain, 'chain.json')))
    assert [(p['seq'], p['dir']) for p in ch['points']] == [(2, 'base')]
    bm = json.load(open(os.path.join(chain, 'base', 'manifest.json')))
    assert bm['seq'] == 2 and bm['note'].startswith('committed from ') and bm['checksums_after_commit'] is True
    d = _wait(stack, stack.client.post('/jobs/delete_chain', json={'target': tgt, 'chain_dir': 'F/v_vm-1.chain'}, headers=H).get_json()['id'])
    assert d['result'] == {'removed': True} and not os.path.exists(chain)


def test_finished_jobs_drop_their_request_and_only_the_newest_are_kept(stack, monkeypatch):
    """Finished jobs stayed in memory forever, each with its full request (the target's password), and their
    json files under <data_dir>/jobs were never removed."""
    H = {'Authorization': 'Bearer t0k'}
    monkeypatch.setattr(stack.engine, 'KEEP_FINISHED', 3)
    tgt = {'uri': 'smb://nas/share/hcm', 'username': 'bk', 'password': 'hunter2'}
    ids = [stack.client.post('/jobs/sweep', json={'target': tgt, 'folder': 'F'}, headers=H).get_json()['id'] for _ in range(6)]
    for i in ids:
        try:
            _wait(stack, i)
        except Exception:                               # an evicted job answers 404
            pass
    import time
    t0 = time.time()
    while len(stack.engine.jobs) > 3 and time.time() - t0 < 5:
        time.sleep(0.05)
    assert list(stack.engine.jobs) == ids[3:]
    assert all(j.request == {} for j in stack.engine.jobs.values()), 'no password kept once a job has ended'
    assert sorted(os.listdir(os.path.join(stack.cfg.data_dir, 'jobs'))) == sorted(f'{i}.json' for i in ids[3:])
    assert stack.client.get(f'/jobs/{ids[0]}', headers=H).status_code == 404
    assert 'hunter2' not in ''.join(open(os.path.join(stack.cfg.data_dir, 'jobs', f)).read() for f in os.listdir(os.path.join(stack.cfg.data_dir, 'jobs')))


def test_a_job_cancelled_while_queued_never_runs_and_a_finished_one_is_not_called_cancelled(stack, monkeypatch):
    """Cancel was not honoured for a queued job, and a job that completed was reported 'cancelled' (live: a
    delete_chain cancelled while queued ended 'cancelled' with result {'removed': True})."""
    import threading
    H = {'Authorization': 'Bearer t0k'}
    chain, tgt, _ = _three_point_chain(stack)
    gate = threading.Event()

    def blocking_sweep(job):
        gate.wait(10); return {'removed': []}
    monkeypatch.setattr(stack.engine, 'run_sweep', blocking_sweep)
    first = stack.client.post('/jobs/sweep', json={'target': tgt, 'folder': 'F'}, headers=H).get_json()['id']
    queued = stack.client.post('/jobs/delete_chain', json={'target': tgt, 'chain_dir': 'F/v_vm-1.chain'}, headers=H).get_json()['id']
    assert stack.client.delete(f'/jobs/{queued}', headers=H).get_json()['cancel_requested']
    stack.client.delete(f'/jobs/{first}', headers=H)    # too late for a job that does not look: it completes
    gate.set()
    j1, j2 = _wait(stack, first), _wait(stack, queued)
    assert j1['state'] == 'done' and j1['result'] == {'removed': []}
    assert j2['state'] == 'cancelled' and j2['result'] is None and os.path.isdir(chain), 'the chain was not deleted'


def test_a_prune_cancelled_between_points_stops_with_a_consistent_chain(stack, monkeypatch):
    H = {'Authorization': 'Bearer t0k'}
    chain, tgt, srcs = _three_point_chain(stack)
    real_persist = stack.engine._persist

    def persist(job):
        real_persist(job)
        if job.kind == 'prune' and job.progress.get('dropped') == 1:
            job.cancel()
    monkeypatch.setattr(stack.engine, '_persist', persist)
    j = _wait(stack, stack.client.post('/jobs/prune', json={'target': tgt, 'chain_dir': 'F/v_vm-1.chain', 'keep_min_seq': 2}, headers=H).get_json()['id'])
    assert j['state'] == 'cancelled' and j['error'] == 'cancelled', j
    ch = json.load(open(os.path.join(chain, 'chain.json')))
    assert [(p['seq'], p['dir']) for p in ch['points']] == [(1, 'base'), (2, 'delta-0002')]
    assert sorted(os.listdir(chain)) == ['base', 'chain.json', 'delta-0002']
    assert json.load(open(os.path.join(chain, 'base', 'manifest.json')))['checksums_after_commit'] is True
    v = _wait(stack, stack.client.post('/jobs/verify', json={'target': tgt, 'chain_dir': 'F/v_vm-1.chain'}, headers=H).get_json()['id'])
    assert v['result']['ok'], v


def test_job_files_of_earlier_lives_are_trimmed_at_start(tmp_path, monkeypatch):
    d = tmp_path / 'data' / 'jobs'; d.mkdir(parents=True)
    for i in range(8):
        (d / f'old{i}.json').write_text('{}'); os.utime(d / f'old{i}.json', (1000 + i, 1000 + i))
    monkeypatch.setattr(P.jobs.Engine, 'KEEP_FINISHED', 5)
    P.jobs.Engine(P.config.Config(data_dir=str(tmp_path / 'data'), backend='file'), P.images.FileBackend(), None)
    assert sorted(os.listdir(d)) == [f'old{i}.json' for i in range(3, 8)]


def _three_point_chain(stack):
    """base, delta-0001, delta-0002 of one 3 MiB disk on the file backend -> (chain dir, target, source files)."""
    H = {'Authorization': 'Bearer t0k'}
    disk = 'd0dd5d2c-9c7a-44ec-b6bc-d4ce06bb204d'
    srcs = []
    for i, seed in enumerate((31, 32, 33)):
        cu = f'{i:08d}-0000-0000-0000-000000000000'; p = stack.dev / f'virtio-{cu[:8]}'; _random_file(str(p), 3, seed); srcs.append((cu, str(p)))
    tgt = {'uri': 'smb://nas/share/hcm'}
    for i, (cu, _) in enumerate(srcs):
        point = {'kind': 'full', 'seq': 0} if i == 0 else {'kind': 'delta', 'seq': i, 'previous_seq': i - 1}
        req = {'target': tgt, 'folder': 'F', 'vm': {'uuid': 'vm-1', 'name': 'v'}, 'point': point,
               'devices': [{'uuid': disk, 'type': 'VIRTIO_DISK', 'clone_uuid': cu, 'size': 3 * MiB, 'map': [{'lower': 0, 'upper': 2}]}]}
        j = _wait(stack, stack.client.post('/jobs/backup', json=req, headers=H).get_json()['id']); assert j['state'] == 'done', j
    return os.path.join(stack.mounter.root, P.targets.parse_uri(tgt['uri']).key, 'hcm', 'F', 'v_vm-1.chain'), tgt, [s for _, s in srcs]


def test_a_prune_retried_after_a_crash_never_empties_the_base_manifest(stack):
    """An older proxy saved chain.json only at the end: a crash after nxt's directory was removed left chain.json
    naming it, and the retry read its missing manifest as {} and wrote that over the base. The point then
    'verified OK' with no files and could not be restored."""
    H = {'Authorization': 'Bearer t0k'}
    chain, tgt, srcs = _three_point_chain(stack)
    # the state such a crash leaves: base already holds delta-0001 (files and manifest), delta-0001 is gone,
    # chain.json still lists it
    import shutil
    m1 = json.load(open(os.path.join(chain, 'delta-0001', 'manifest.json')))
    for d in m1['devices']:
        shutil.copyfile(os.path.join(chain, 'delta-0001', d['file']), os.path.join(chain, 'base', d['file']))
    P.manifest.write_json(os.path.join(chain, 'base', 'manifest.json'), dict(m1, dir='base', note='committed from delta-0001 on t'))
    shutil.rmtree(os.path.join(chain, 'delta-0001'))
    j = _wait(stack, stack.client.post('/jobs/prune', json={'target': tgt, 'chain_dir': 'F/v_vm-1.chain', 'keep_min_seq': 1}, headers=H).get_json()['id'])
    assert j['state'] == 'done', j
    assert j['result']['dirs'] == {'1': 'base', '2': 'delta-0002'}
    bm = json.load(open(os.path.join(chain, 'base', 'manifest.json')))
    assert bm['seq'] == 1 and len(bm['devices']) == 1, bm
    v = _wait(stack, stack.client.post('/jobs/verify', json={'target': tgt, 'chain_dir': 'F/v_vm-1.chain'}, headers=H).get_json()['id'])
    assert v['result']['ok'] and v['result']['points']['base']['checked'] == 1, v


def test_a_prune_that_stops_at_any_step_can_be_run_again(stack, monkeypatch):
    """chain.json is saved after every dropped point; a missing manifest stops the prune instead of being written as {}."""
    H = {'Authorization': 'Bearer t0k'}
    chain, tgt, srcs = _three_point_chain(stack)
    real_save, calls = P.manifest.save_chain, []

    def save_once_then_crash(d, c):                      # the second dropped point stops between manifest and chain.json
        calls.append(1)
        if len(calls) == 2:
            raise OSError('share dropped')
        real_save(d, c)
    monkeypatch.setattr(P.manifest, 'save_chain', save_once_then_crash)
    j = _wait(stack, stack.client.post('/jobs/prune', json={'target': tgt, 'chain_dir': 'F/v_vm-1.chain', 'keep_min_seq': 2}, headers=H).get_json()['id'])
    assert j['state'] == 'failed'
    assert [p['dir'] for p in json.load(open(os.path.join(chain, 'chain.json')))['points']] == ['base', 'delta-0002']
    monkeypatch.setattr(P.manifest, 'save_chain', real_save)
    j = _wait(stack, stack.client.post('/jobs/prune', json={'target': tgt, 'chain_dir': 'F/v_vm-1.chain', 'keep_min_seq': 2}, headers=H).get_json()['id'])
    assert j['state'] == 'done' and j['result']['dirs'] == {'2': 'base'}, j
    assert sorted(os.listdir(chain)) == ['base', 'chain.json']
    assert open(os.path.join(chain, 'base', 'd0dd5d2c-9c7a-44ec-b6bc-d4ce06bb204d.qcow2'), 'rb').read() == open(srcs[2], 'rb').read()
    v = _wait(stack, stack.client.post('/jobs/verify', json={'target': tgt, 'chain_dir': 'F/v_vm-1.chain'}, headers=H).get_json()['id'])
    assert v['result']['ok'] and v['result']['points']['base']['checked'] == 1, v


def test_verify_heals_once_the_checksums_an_older_proxy_left_after_a_prune(stack):
    """Before 0.6.3 a prune left stale checksums in the base (committed into) and the point after it (rebased);
    they healed only on a next prune that may never come. The verify job re-takes exactly those two once."""
    H = {'Authorization': 'Bearer t0k'}
    chain, tgt, _ = _three_point_chain(stack)

    def stale(point, **extra):
        p = os.path.join(chain, point, 'manifest.json'); m = json.load(open(p))
        m['devices'][0]['sha256'] = '0' * 64; m.update(extra); P.manifest.write_json(p, m)
    stale('base', note='committed from delta-0000 on 2026-10-01T03:00:00Z')
    stale('delta-0001')
    stale('delta-0002')                                  # not one an old prune touched: stays a mismatch
    v = _wait(stack, stack.client.post('/jobs/verify', json={'target': tgt, 'chain_dir': 'F/v_vm-1.chain'}, headers=H).get_json()['id'])
    r = v['result']
    assert r['healed'] == ['base', 'delta-0001'], r
    assert r['points']['base']['ok'] and r['points']['delta-0001']['ok'] and not r['points']['delta-0002']['ok']
    bm = json.load(open(os.path.join(chain, 'base', 'manifest.json')))
    assert bm['checksums_after_commit'] is True and bm['healed_at']
    assert json.load(open(os.path.join(chain, 'delta-0001', 'manifest.json')))['healed_at']
    # once: a base with the mark is never re-hashed again, so later damage is reported
    stale('base')
    v = _wait(stack, stack.client.post('/jobs/verify', json={'target': tgt, 'chain_dir': 'F/v_vm-1.chain', 'seq': 0}, headers=H).get_json()['id'])
    assert v['result']['healed'] == [] and not v['result']['points']['base']['ok']


def test_verify_leaves_a_chain_that_was_never_pruned_alone(stack):
    H = {'Authorization': 'Bearer t0k'}
    chain, tgt, _ = _three_point_chain(stack)
    p = os.path.join(chain, 'base', 'manifest.json'); m = json.load(open(p)); m['devices'][0]['sha256'] = '0' * 64; P.manifest.write_json(p, m)
    v = _wait(stack, stack.client.post('/jobs/verify', json={'target': tgt, 'chain_dir': 'F/v_vm-1.chain'}, headers=H).get_json()['id'])
    assert v['result']['healed'] == [] and not v['result']['points']['base']['ok']


def test_a_point_without_a_manifest_stops_the_prune_and_leaves_the_base_alone(stack):
    H = {'Authorization': 'Bearer t0k'}
    chain, tgt, _ = _three_point_chain(stack)
    before = open(os.path.join(chain, 'base', 'manifest.json')).read()
    os.unlink(os.path.join(chain, 'delta-0001', 'manifest.json'))
    j = _wait(stack, stack.client.post('/jobs/prune', json={'target': tgt, 'chain_dir': 'F/v_vm-1.chain', 'keep_min_seq': 2}, headers=H).get_json()['id'])
    assert j['state'] == 'failed' and 'no readable manifest' in j['error']
    assert open(os.path.join(chain, 'base', 'manifest.json')).read() == before


@pytest.mark.skipif(not (__import__('shutil').which('qemu-img') and __import__('shutil').which('qemu-io')), reason='qemu-img / qemu-io not installed')
def test_prune_on_qcow2_leaves_checksums_that_verify(tmp_path):
    """Retention on the real backend: the commit rewrites the base and the rebase rewrites the next delta's
    header, so both manifests need fresh checksums. With the old ones every later verification reported
    'checksum differs' and a restore with verification refused the chain."""
    chain_dir, fname, engine, qemu_io = _qcow2_chain(tmp_path)
    job = P.jobs.Job('prune', {'target': {}, 'chain_dir': 'F/v.chain', 'keep_min_seq': 2})
    out = P.jobs.Engine.run_prune(engine, job)
    assert out == {'dirs': {'2': 'base', '3': 'delta-0003'}, 'dropped': 2}
    assert sorted(os.listdir(chain_dir)) == ['base', 'chain.json', 'delta-0003']
    for name in ('base', 'delta-0003'):
        v = P.manifest.verify_point(str(chain_dir / name))
        assert v['ok'], f'{name}: {v["mismatches"]}'
    # and the content is still each point's own
    qemu_io(chain_dir / 'base' / fname, 'read -P 0xaa 0 1M', 'read -P 0xbb 1M 1M', 'read -P 0xcc 2M 1M', 'read -P 0xaa 3M 1M', readonly=True)
    qemu_io(chain_dir / 'delta-0003' / fname, 'read -P 0xbb 1M 1M', 'read -P 0xcc 2M 1M', 'read -P 0xdd 3M 1M', readonly=True)


@pytest.mark.skipif(not (__import__('shutil').which('qemu-img') and __import__('shutil').which('qemu-io')), reason='qemu-img / qemu-io not installed')
def test_prune_on_qcow2_stopped_between_manifest_and_chain_json_finishes_with_checksums_that_verify(tmp_path, monkeypatch):
    chain_dir, fname, engine, qemu_io = _qcow2_chain(tmp_path)
    real_save, calls = P.manifest.save_chain, []

    def crash_on_second(d, c):
        calls.append(1)
        if len(calls) == 2:
            raise OSError('share dropped')
        real_save(d, c)
    monkeypatch.setattr(P.manifest, 'save_chain', crash_on_second)
    with pytest.raises(OSError):
        P.jobs.Engine.run_prune(engine, P.jobs.Job('prune', {'target': {}, 'chain_dir': 'F/v.chain', 'keep_min_seq': 2}))
    monkeypatch.setattr(P.manifest, 'save_chain', real_save)
    out = P.jobs.Engine.run_prune(engine, P.jobs.Job('prune', {'target': {}, 'chain_dir': 'F/v.chain', 'keep_min_seq': 2}))
    assert out == {'dirs': {'2': 'base', '3': 'delta-0003'}, 'dropped': 1}
    assert sorted(os.listdir(chain_dir)) == ['base', 'chain.json', 'delta-0003']
    for name in ('base', 'delta-0003'):
        v = P.manifest.verify_point(str(chain_dir / name))
        assert v['ok'], f'{name}: {v["mismatches"]}'
    qemu_io(chain_dir / 'delta-0003' / fname, 'read -P 0xaa 0 1M', 'read -P 0xbb 1M 1M', 'read -P 0xcc 2M 1M', 'read -P 0xdd 3M 1M', readonly=True)


def _qcow2_chain(tmp_path):
    """base + delta-0001..0003 of one 4 MiB qcow2 disk with manifests as a backup leaves them, and an
    engine stand-in for run_prune -> (chain dir, file name, engine, qemu_io)."""
    import subprocess
    be = P.images.NbdBackend(P.images.NbdPool(0, str(tmp_path)))
    root = tmp_path / 'target'; chain_dir = root / 'F' / 'v.chain'
    fname = 'disk.qcow2'

    def qemu_io(path, *cmds, readonly=False):
        args = ['qemu-io'] + (['-r'] if readonly else []) + ['-f', 'qcow2'] + [x for c in cmds for x in ('-c', c)]
        r = subprocess.run(args + [str(path)], capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, r.stdout + r.stderr

    points, prev = [], None
    for seq, (name, write) in enumerate((('base', 'write -P 0xaa 0 4M'), ('delta-0001', 'write -P 0xbb 1M 1M'),
                                         ('delta-0002', 'write -P 0xcc 2M 1M'), ('delta-0003', 'write -P 0xdd 3M 1M'))):
        d = chain_dir / name; d.mkdir(parents=True)
        be.create(str(d / fname), 4 * MiB, backing=str(prev) if prev else None)
        qemu_io(d / fname, write)
        prev = d / fname
        points.append({'kind': 'delta' if seq else 'full', 'seq': seq, 'dir': name, 'previous_seq': seq - 1 if seq else None, 'created_at': 't'})
    for pt in points:                                   # checksums as the backup job leaves them: of the finished files
        d = chain_dir / pt['dir']
        P.manifest.write_json(str(d / P.manifest.POINT_FILE), dict(pt, devices=[
            {'uuid': 'u', 'type': 'VIRTIO_DISK', 'file': fname, 'size': 4 * MiB, 'full': False, 'sha256': P.manifest.sha256_file(str(d / fname))}]))
    P.manifest.save_chain(str(chain_dir), {'vm': {'uuid': 'vm'}, 'points': points})
    for pt in points:
        assert P.manifest.verify_point(str(chain_dir / pt['dir']))['ok']

    engine = types.SimpleNamespace(backend=be, _with_target=lambda req: str(root), _release_target=lambda req: None,
                                   _persist=lambda job: None, _rehash=getattr(P.jobs.Engine, '_rehash', None))
    return chain_dir, fname, engine, qemu_io


def test_synthesize_builds_a_new_chain_from_a_point_without_touching_the_old_one(stack):
    """A synthetic full: point 1 (a delta) becomes the base of a new chain with the same files,
    devices and definition and fresh checksums; the source chain is left as it was."""
    H = {'Authorization': 'Bearer t0k'}
    disk = 'd0dd5d2c-9c7a-44ec-b6bc-d4ce06bb204d'
    tgt = {'uri': 'smb://nas/share/hcm'}
    base_req = {'target': tgt, 'folder': 'F', 'vm': {'uuid': 'vm-s', 'name': 's'}, 'chain_dir': 'F/s_old.chain', 'definition': {'name': 's'}}
    srcs = []
    for i, seed in enumerate((31, 32)):
        cu = f'{i + 50:08d}-0000-0000-0000-000000000000'; pth = stack.dev / f'virtio-{cu[:8]}'; _random_file(str(pth), 3, seed); srcs.append(str(pth))
        point = {'kind': 'full', 'seq': 0} if i == 0 else {'kind': 'delta', 'seq': 1, 'previous_seq': 0}
        req = dict(base_req, point=point, devices=[{'uuid': disk, 'type': 'VIRTIO_DISK', 'clone_uuid': cu, 'size': 3 * MiB, 'map': [{'lower': 0, 'upper': 2}], 'serial': 7 + i}])
        assert _wait(stack, stack.client.post('/jobs/backup', json=req, headers=H).get_json()['id'])['state'] == 'done'
    root = os.path.join(stack.mounter.root, P.targets.parse_uri(tgt['uri']).key, 'hcm', 'F')
    before = json.load(open(os.path.join(root, 's_old.chain', 'chain.json')))
    assert stack.client.post('/jobs/synthesize', json={'target': tgt, 'chain_dir': 'F/s_old.chain'}, headers=H).status_code == 400
    j = _wait(stack, stack.client.post('/jobs/synthesize', json={'target': tgt, 'chain_dir': 'F/s_old.chain', 'seq': 1, 'new_chain_dir': 'F/s_new.chain',
                                                                 'run_id': 99}, headers=H).get_json()['id'])
    assert j['state'] == 'done', j
    assert j['result']['point_dir'] == 'base' and j['result']['chain_dir'] == 'F/s_new.chain' and j['result']['bytes_written'] == 3 * MiB
    new = os.path.join(root, 's_new.chain')
    assert open(os.path.join(new, 'base', f'{disk}.qcow2'), 'rb').read() == open(srcs[1], 'rb').read()
    pm = json.load(open(os.path.join(new, 'base', 'manifest.json')))
    assert pm['kind'] == 'full' and pm['seq'] == 0 and pm['synthetic_from'] == {'chain_dir': 'F/s_old.chain', 'seq': 1}
    assert pm['definition'] == {'name': 's'} and pm['devices'][0]['serial'] == 8 and pm['run_id'] == 99
    assert [p['dir'] for p in json.load(open(os.path.join(new, 'chain.json')))['points']] == ['base']
    v = _wait(stack, stack.client.post('/jobs/verify', json={'target': tgt, 'chain_dir': 'F/s_new.chain'}, headers=H).get_json()['id'])
    assert v['result']['ok'], v
    after = json.load(open(os.path.join(root, 's_old.chain', 'chain.json')))
    assert after['points'] == before['points'], 'the source chain is untouched'
    again = _wait(stack, stack.client.post('/jobs/synthesize', json={'target': tgt, 'chain_dir': 'F/s_old.chain', 'seq': 1, 'new_chain_dir': 'F/s_new.chain'}, headers=H).get_json()['id'])
    assert again['state'] == 'failed' and 'already has a base' in again['error']
    bad = _wait(stack, stack.client.post('/jobs/synthesize', json={'target': tgt, 'chain_dir': 'F/s_old.chain', 'seq': 1, 'new_chain_dir': '../x'}, headers=H).get_json()['id'])
    assert bad['state'] == 'failed'


def test_extents_to_intervals_merges_and_rounds():
    f = P.images.extents_to_intervals
    assert f([(0, MiB), (MiB, MiB)]) == [{'lower': 0, 'upper': 1}]
    assert f([(MiB // 2, MiB)]) == [{'lower': 0, 'upper': 1}], 'partial blocks are rounded outwards'
    assert f([(5 * MiB, MiB), (9 * MiB, 2 * MiB), (0, 0)]) == [{'lower': 5, 'upper': 5}, {'lower': 9, 'upper': 10}]
    assert f([]) == []


def test_stage_writes_allocated_blocks_into_a_staging_device_and_flatten_filters(stack):
    H = {'Authorization': 'Bearer t0k'}
    disk = 'd0dd5d2c-9c7a-44ec-b6bc-d4ce06bb204d'; nvram = 'a26166e5-ddf9-4665-83f8-e6dd5254019a'
    src = stack.dev / 'virtio-aaaa0001'; _random_file(str(src), 4, 31)
    with open(str(src), 'r+b') as fh:            # block 2 is all zeros: must not be copied
        fh.seek(2 * MiB); fh.write(bytes(MiB))
    (stack.dev / 'virtio-bbbb0001').write_bytes(b'N' * MiB)
    tgt = {'uri': 'smb://nas/share/hcm'}
    req = {'target': tgt, 'folder': 'F', 'vm': {'uuid': 'vm-9', 'name': 'r'}, 'point': {'kind': 'full', 'seq': 0},
           'devices': [{'uuid': disk, 'type': 'VIRTIO_DISK', 'clone_uuid': 'aaaa0001-0000-0000-0000-000000000000', 'size': 4 * MiB, 'map': [{'lower': 0, 'upper': 3}]},
                       {'uuid': nvram, 'type': 'NVRAM', 'clone_uuid': 'bbbb0001-0000-0000-0000-000000000000', 'size': MiB, 'map': [{'lower': 0, 'upper': 0}]}]}
    assert _wait(stack, stack.client.post('/jobs/backup', json=req, headers=H).get_json()['id'])['state'] == 'done'
    # staging device appears as a (zeroed) hot-added disk on the proxy
    staging = stack.dev / 'virtio-cccc0001'; staging.write_bytes(bytes(4 * MiB))
    j = _wait(stack, stack.client.post('/jobs/stage', json={'target': tgt, 'chain_dir': 'F/r_vm-9.chain', 'seq': 0,
                                                            'devices': [{'uuid': disk, 'staging_clone_uuid': 'cccc0001-0000-0000-0000-000000000000'}]}, headers=H).get_json()['id'])
    assert j['state'] == 'done', j
    assert j['result']['devices'][0]['blocks'] == 3 and j['result']['bytes_written'] == 3 * MiB
    assert open(str(staging), 'rb').read() == open(str(src), 'rb').read()
    # flatten restricted to the NVRAM only, renamed, with a definition file
    f = _wait(stack, stack.client.post('/jobs/flatten', json={'target': tgt, 'chain_dir': 'F/r_vm-9.chain', 'seq': 0, 'out_dir': 'F/_restore/r',
                                                              'only_uuids': [nvram], 'files': {nvram: 'NEW.qcow2'}, 'definition_xml': '<domain/>', 'definition_name': 'r.xml'}, headers=H).get_json()['id'])
    out = os.path.join(stack.mounter.root, P.targets.parse_uri(tgt['uri']).key, 'hcm', 'F', '_restore', 'r')
    assert sorted(os.listdir(out)) == ['NEW.qcow2', 'r.xml'] and f['result']['files'][0]['uuid'] == nvram


def test_a_disk_image_takes_the_whole_clone_and_a_delta_copies_a_grown_tail(stack):
    """HyperCore shows a guest its disk rounded up to whole MiB. An older backup service capped disk
    images at the API capacity, cutting off that last partial MiB (and the backup GPT in it): the
    cap now applies to NVRAM/vTPM only, and the first delta on such a chain copies the missing end."""
    H = {'Authorization': 'Bearer t0k'}
    disk = 'b1b1b1b1-0000-4000-8000-000000000001'
    src = stack.dev / 'virtio-eeee0001'
    data = bytearray(random.Random(7).randbytes(3 * MiB)); src.write_bytes(bytes(data))
    tgt = {'uri': 'smb://nas/share/hcm'}
    full = {'target': tgt, 'folder': 'F', 'vm': {'uuid': 'vm-t', 'name': 't'}, 'point': {'kind': 'full', 'seq': 0},
            'devices': [{'uuid': disk, 'type': 'VIRTIO_DISK', 'clone_uuid': 'eeee0001-0000-0000-0000-000000000000', 'size': 3 * MiB,
                         'image_size': 2 * MiB + 4096, 'map': [{'lower': 0, 'upper': 2}]}]}
    j = _wait(stack, stack.client.post('/jobs/backup', json=full, headers=H).get_json()['id']); assert j['state'] == 'done', j
    assert j['result']['devices'][0]['size'] == 3 * MiB, 'an image_size from an older backup service no longer caps a disk'
    # a chain written capped: shorten the base image and its manifest, as the old code left it
    chain = os.path.join(stack.mounter.root, P.targets.parse_uri(tgt['uri']).key, 'hcm', 'F', 't_vm-t.chain')
    base = os.path.join(chain, 'base', next(f for f in os.listdir(os.path.join(chain, 'base')) if f.endswith('.qcow2')))
    open(base, 'r+b').truncate(2 * MiB + 4096)
    import json as _j
    m = _j.load(open(os.path.join(chain, 'base', 'manifest.json'))); m['devices'][0]['size'] = 2 * MiB + 4096
    _j.dump(m, open(os.path.join(chain, 'base', 'manifest.json'), 'w'))
    # the next delta: nothing changed on the disk (empty snapDiff), yet the end the base lacks is copied
    delta = dict(full, point={'kind': 'delta', 'seq': 1, 'previous_seq': 0},
                 devices=[dict(full['devices'][0], image_size=0, map=[])])
    j = _wait(stack, stack.client.post('/jobs/backup', json=delta, headers=H).get_json()['id']); assert j['state'] == 'done', j
    d = j['result']['devices'][0]
    assert d['size'] == 3 * MiB and d['blocks'] == 1, 'the block holding the old end, up to the new end'
    img = os.path.join(chain, j['result']['point_dir'], d['file'])
    assert open(img, 'rb').read()[2 * MiB:] == bytes(data[2 * MiB:])
    assert P.jobs.grown_tail(None, 5) is None and P.jobs.grown_tail(3 * MiB, 3 * MiB) is None
    assert P.jobs.grown_tail(100_000_000_000, 100_000_595_968) == {'lower': 95367, 'upper': 95367}


def test_copier_clamps_to_a_smaller_destination(tmp_path):
    src, dst = str(tmp_path / 'src'), str(tmp_path / 'dst')
    _random_file(src, 1, 44); open(dst, 'wb').truncate(540672)
    written = P.copier.copy_intervals(src, dst, [{'lower': 0, 'upper': 0}], writers=1)
    assert written == 540672 and os.path.getsize(dst) == 540672
    assert open(dst, 'rb').read() == open(src, 'rb').read()[:540672]


def test_backup_honours_image_size_and_flatten_shrinks(stack):
    H = {'Authorization': 'Bearer t0k'}
    nv = 'a26166e5-ddf9-4665-83f8-e6dd5254019a'
    (stack.dev / 'virtio-dddd0001').write_bytes(b'V' * MiB)
    tgt = {'uri': 'smb://nas/share/hcm'}
    req = {'target': tgt, 'folder': 'F', 'vm': {'uuid': 'vm-n', 'name': 'n'}, 'point': {'kind': 'full', 'seq': 0},
           'devices': [{'uuid': nv, 'type': 'NVRAM', 'clone_uuid': 'dddd0001-0000-0000-0000-000000000000', 'size': MiB, 'image_size': 540672, 'map': [{'lower': 0, 'upper': 0}]}]}
    j = _wait(stack, stack.client.post('/jobs/backup', json=req, headers=H).get_json()['id']); assert j['state'] == 'done', j
    chain = os.path.join(stack.mounter.root, P.targets.parse_uri(tgt['uri']).key, 'hcm', 'F', 'n_vm-n.chain')
    assert os.path.getsize(os.path.join(chain, 'base', f'nvram-{nv}.qcow2')) == 540672 and j['result']['devices'][0]['size'] == 540672
    # an older chain with a 1 MiB NVRAM: flatten shrinks it to the requested size
    big = os.path.join(chain, 'base', f'nvram-{nv}.qcow2'); open(big, 'ab').truncate(MiB)
    import json as _j
    m = _j.load(open(os.path.join(chain, 'base', 'manifest.json'))); m['devices'][0]['size'] = MiB; _j.dump(m, open(os.path.join(chain, 'base', 'manifest.json'), 'w'))
    f = _wait(stack, stack.client.post('/jobs/flatten', json={'target': tgt, 'chain_dir': 'F/n_vm-n.chain', 'seq': 0, 'out_dir': 'F/_restore/n', 'sizes': {nv: 540672}}, headers=H).get_json()['id'])
    assert f['state'] == 'done', f
    assert os.path.getsize(os.path.join(os.path.dirname(chain), '_restore', 'n', f'nvram-{nv}.qcow2')) == 540672


# ----------------------------------------------------------------------------- file-level recovery (mount manager)
SFDISK = '{"partitiontable": {"label": "gpt", "unit": "sectors", "partitions": [{"node": "/dev/nbd1p1", "start": 2048, "size": 1363968, "type": "C12A7328-F81F-11D2-BA4B-00A0C93EC93B"}, {"node": "/dev/nbd1p2", "start": 1366016, "size": 3907584, "type": "0FC63DAF-8483-4772-8E79-3D69D8477DE4"}]}}'


def test_sfdisk_and_blkid_parsing():
    parts = P.mounts.partitions_from_sfdisk(SFDISK, '/dev/nbd1', 15_000_928_256)
    assert parts[0] == {'name': 'p1', 'start_bytes': 2048 * 512, 'size_bytes': 1363968 * 512, 'type': 'C12A7328-F81F-11D2-BA4B-00A0C93EC93B'}
    assert parts[1]['name'] == 'p2' and parts[1]['start_bytes'] == 1366016 * 512
    whole = P.mounts.partitions_from_sfdisk('', '/dev/nbd2', 123)
    assert whole == [{'name': 'disk', 'start_bytes': 0, 'size_bytes': 123, 'type': None}]
    assert P.mounts.parse_blkid('DEVNAME=/dev/loop3\nUUID=a-b\nTYPE=ext4\nLABEL=root\n') == {'DEVNAME': '/dev/loop3', 'UUID': 'a-b', 'TYPE': 'ext4', 'LABEL': 'root'}


class _FakeRun:
    """Answers the system commands the mount manager issues and records them; mounts become plain directories."""
    def __init__(self, tmp, fstypes):
        self.tmp, self.fstypes, self.cmds, self.loops, self.dms = tmp, fstypes, [], 0, []
    def __call__(self, cmd, **kw):
        self.cmds.append(cmd); out = ''
        if cmd[0] == 'blockdev': out = '2000683008'
        elif cmd[0] == 'sfdisk': out = SFDISK
        elif cmd[0] == 'losetup': self.loops += 1; out = f'/dev/loop{self.loops}'
        elif cmd[0] == 'dmsetup' and cmd[1] == 'create': self.dms.append(cmd[2])
        elif cmd[0] == 'dmsetup' and cmd[1] == 'info': out = str(self.dms.index(cmd[-1]) + 1)       # minor = creation order
        elif cmd[0] == 'blkid':
            dev = cmd[-1]; idx = f'p{dev.rsplit("-", 1)[-1]}' if dev.startswith('/dev/dm-') else 'p2'; out = f'TYPE={self.fstypes.get(idx, "ext4")}\nLABEL={idx}\n'
        elif cmd[0] == 'mount':
            mp = cmd[-1]; (pathlib := __import__('pathlib')).Path(mp, 'etc').mkdir(parents=True, exist_ok=True)
            pathlib.Path(mp, 'etc', 'hostname').write_text('exptest\n'); pathlib.Path(mp, 'etc', 'hosts').write_text('127.0.0.1 localhost\n')
        return types.SimpleNamespace(returncode=0, stdout=out, stderr='')


@pytest.fixture
def flr(tmp_path):
    cfg = P.config.Config(api_token='t0k', data_dir=str(tmp_path / 'data'), dev_dir=str(tmp_path / 'dev'), backend='file')
    mounter = _FakeMounter(str(tmp_path / 'targets'))
    # a chain with one point and one disk image (content irrelevant: the fake `run` fabricates partitions)
    root = mounter.acquire('smb://nas/share/hcm', None, None)
    chain = os.path.join(root, 'F', 'v_vm-1.chain'); os.makedirs(os.path.join(chain, 'base'))
    open(os.path.join(chain, 'base', 'disk.qcow2'), 'wb').truncate(4 * MiB)
    P.manifest.write_json(os.path.join(chain, 'base', 'manifest.json'), {'seq': 0, 'devices': [{'uuid': 'd', 'type': 'VIRTIO_DISK', 'file': 'disk.qcow2', 'size': 4 * MiB},
                                                                                              {'uuid': 'n', 'type': 'NVRAM', 'file': 'nvram.qcow2', 'size': 540672}]})
    P.manifest.save_chain(chain, {'points': [{'seq': 0, 'dir': 'base', 'kind': 'full'}]})
    run = _FakeRun(tmp_path, {'p1': 'vfat', 'p2': 'ext4'})
    mm = P.mounts.MountManager(cfg, P.images.FileBackend(), mounter, run=run, idle_seconds=1)
    return types.SimpleNamespace(mm=mm, run=run, cfg=cfg, mounter=mounter)


def test_mount_browse_zip_and_unmount(flr):
    m = flr.mm.mount({'uri': 'smb://nas/share/hcm'}, 'F/v_vm-1.chain', 0)
    assert [f['name'] for f in m.filesystems] == ['disk1-p1', 'disk1-p2'] and m.filesystems[1]['fstype'] == 'ext4'
    cmds = flr.run.cmds
    assert any(c[0] == 'losetup' and '--read-only' in c and '--offset' in c and c[c.index('--offset') + 1] == str(2048 * 512) for c in cmds), 'read-only loop at the partition offset'
    assert any(c[0] == 'dmsetup' and c[1] == 'create' and '--noudevsync' in c and ' snapshot /dev/loop' in c[-1] for c in cmds), 'copy-on-write overlay'
    assert any(c[0] == 'blkid' and '-p' in c and c[-1] == '/dev/dm-1' for c in cmds), 'probed via the kernel dm node'
    assert any(c[:4] == ['mount', '-t', 'ext4', '-o'] and c[4] == 'ro,noload' for c in cmds), 'ext4 mounted read-only without journal replay'
    top = flr.mm.ls(m.id, '/')
    assert [e['name'] for e in top['entries']] == ['disk1-p1', 'disk1-p2'] and top['entries'][1]['fstype'] == 'ext4'
    lst = flr.mm.ls(m.id, '/disk1-p2/etc')
    assert [e['name'] for e in lst['entries']] == ['hostname', 'hosts'] and lst['entries'][0]['kind'] == 'file' and lst['entries'][0]['size'] == 8
    fh, size, name = flr.mm.open_file(m.id, '/disk1-p2/etc/hostname'); assert fh.read() == b'exptest\n' and size == 8 and name == 'hostname'; fh.close()
    escaped = flr.mm.ls(m.id, '/disk1-p2/../../etc')          # '..' is neutralised, never escapes the mount
    assert [e['name'] for e in escaped['entries']] == ['hostname', 'hosts']
    with pytest.raises(FileNotFoundError):
        flr.mm.open_file(m.id, '/nope/x')
    import zipfile, io
    data = b''.join(flr.mm.iter_zip(m.id, ['/disk1-p2/etc', '/disk1-p1']))
    names = sorted(zipfile.ZipFile(io.BytesIO(data)).namelist())
    assert names == ['disk1-p1/etc/hostname', 'disk1-p1/etc/hosts', 'disk1-p2/etc/hostname', 'disk1-p2/etc/hosts']
    flr.mm.unmount(m.id)
    tail = [c[0] for c in flr.run.cmds[-8:]]
    assert tail.count('umount') == 2 and 'dmsetup' in tail and 'losetup' in tail and 'smb://nas/share/hcm' in flr.mounter.released
    assert not os.path.exists(m.root) and m.id not in flr.mm.mounts


def test_links_in_the_guest_never_lead_out_of_the_backup(flr, tmp_path):
    """Symbolic links are the guest's: followed with the kernel's resolver they lead into the proxy (its
    token, its TLS key, every tenant's images under the mount directory). They are resolved inside the
    filesystem they are on, as the guest itself would."""
    outside = tmp_path / 'proxy-secret'; outside.mkdir(); (outside / 'token').write_text('s3cret')
    m = flr.mm.mount({'uri': 'smb://nas/share/hcm'}, 'F/v_vm-1.chain', 0)
    root = m.filesystems[1]['mountpoint']
    os.makedirs(os.path.join(root, 'usr', 'share')); open(os.path.join(root, 'usr', 'share', 'zone'), 'w').write('UTC')
    os.symlink(str(outside / 'token'), os.path.join(root, 'etc', 'abs-file'))          # absolute, to a proxy file
    os.symlink(str(outside), os.path.join(root, 'etc', 'abs-dir'))                     # absolute, to a proxy directory
    os.symlink('../../../../../../..' + str(outside / 'token'), os.path.join(root, 'etc', 'rel-up'))
    os.symlink('/usr/share/zone', os.path.join(root, 'etc', 'localtime'))              # absolute, exists in the guest
    os.symlink('../usr/share', os.path.join(root, 'etc', 'rel-dir'))                   # relative, inside the guest
    os.symlink('loop-b', os.path.join(root, 'etc', 'loop-a')); os.symlink('loop-a', os.path.join(root, 'etc', 'loop-b'))

    for p in ('/disk1-p2/etc/abs-file', '/disk1-p2/etc/rel-up', '/disk1-p2/etc/abs-dir/token', '/disk1-p2/etc/loop-a'):
        with pytest.raises(FileNotFoundError):
            flr.mm.open_file(m.id, p)
    with pytest.raises(FileNotFoundError):
        flr.mm.ls(m.id, '/disk1-p2/etc/abs-dir')
    # a link that stays inside the guest works, absolute or relative
    fh, size, name = flr.mm.open_file(m.id, '/disk1-p2/etc/localtime'); assert fh.read() == b'UTC' and name == 'zone'; fh.close()
    assert [e['name'] for e in flr.mm.ls(m.id, '/disk1-p2/etc/rel-dir')['entries']] == ['zone']
    kinds = {e['name']: e['kind'] for e in flr.mm.ls(m.id, '/disk1-p2/etc')['entries']}
    assert kinds['abs-file'] == 'link' and kinds['hostname'] == 'file', 'a link is listed as a link, not as its target'
    import zipfile, io
    names = zipfile.ZipFile(io.BytesIO(b''.join(flr.mm.iter_zip(m.id, ['/disk1-p2/etc'])))).namelist()
    assert sorted(names) == ['disk1-p2/etc/hostname', 'disk1-p2/etc/hosts'], 'a zip holds files, never what a link points at'
    assert not any(x.endswith(str(outside / 'token')) for x in flr.mm.iso_command(m.id, ['/disk1-p2/etc/abs-file', '/disk1-p2/etc/hosts']))
    flr.mm.unmount(m.id)


def test_nothing_mountable_names_the_reason_per_partition(flr):
    """The proxy's log is out of reach for most admins: the error itself says why each partition
    was left out."""
    orig = flr.run.__call__
    def run(cmd, **kw):
        if cmd[0] == 'blkid':
            return types.SimpleNamespace(returncode=0, stdout='TYPE=zfs_member\n' if cmd[-1] == '/dev/dm-1' else '', stderr='')
        return orig(cmd, **kw)
    flr.mm.run = run
    with pytest.raises(RuntimeError) as e:
        flr.mm.mount({'uri': 'smb://nas/share/hcm'}, 'F/v_vm-1.chain', 0)
    assert str(e.value) == ("no mountable filesystem found in this point (disk1-p1: unsupported filesystem 'zfs_member'; "
                            "disk1-p2: no filesystem recognised (blkid returned nothing))")


def test_an_unreadable_partition_table_and_a_failing_mount_are_reported(flr):
    orig = flr.run.__call__
    def run(cmd, **kw):
        if cmd[0] == 'sfdisk':
            return types.SimpleNamespace(returncode=1, stdout='', stderr='')
        if cmd[0] == 'blkid':
            return types.SimpleNamespace(returncode=0, stdout='PTUUID=x\nPTTYPE=gpt\n', stderr='')
        return orig(cmd, **kw)
    flr.mm.run = run
    with pytest.raises(RuntimeError, match=r'disk1-disk: a gpt partition table that could not be read'):
        flr.mm.mount({'uri': 'smb://nas/share/hcm'}, 'F/v_vm-1.chain', 0)
    # a filesystem that will not mount is left out with its reason; the others stay browsable
    mounts = []
    def run2(cmd, **kw):
        if cmd[0] == 'mount':
            mounts.append(cmd)
            if len(mounts) == 1:
                return types.SimpleNamespace(returncode=32, stdout='', stderr='wrong fs type, bad option, bad superblock')
        return orig(cmd, **kw)
    flr.mm.run = run2
    m = flr.mm.mount({'uri': 'smb://nas/share/hcm'}, 'F/v_vm-1.chain', 0)
    assert [f['name'] for f in m.filesystems] == ['disk1-p2']
    assert m.public()['skipped'][0]['name'] == 'disk1-p1' and 'mount failed' in m.public()['skipped'][0]['reason']
    assert 'bad superblock' in m.public()['skipped'][0]['reason']


def test_a_gpt_disk_read_as_its_protective_mbr_is_reported_with_what_sector_1_holds(flr, monkeypatch):
    pmbr = '{"partitiontable": {"label": "dos", "unit": "sectors", "partitions": [{"node": "/dev/nbd2p1", "start": 1, "size": 195312499, "type": "ee"}]}}'
    orig = flr.run.__call__
    def run(cmd, **kw):
        if cmd[0] == 'sfdisk':
            return types.SimpleNamespace(returncode=0, stdout=pmbr, stderr='GPT PMBR size mismatch\n')
        if cmd[:2] == ['blockdev', '--getss']:
            return types.SimpleNamespace(returncode=0, stdout='512', stderr='')
        return orig(cmd, **kw)
    flr.mm.run = run
    monkeypatch.setattr(P.mounts.MountManager, '_sector', staticmethod(lambda dev, lba: b'\x00' * 512))
    with pytest.raises(RuntimeError) as e:
        flr.mm.mount({'uri': 'smb://nas/share/hcm'}, 'F/v_vm-1.chain', 0)
    assert ('disk1: only the protective MBR of a GPT disk could be read; sector 1 holds zeros, sector size 512; '
            'sfdisk: GPT PMBR size mismatch') in str(e.value)
    assert not any(c[0] == 'losetup' for c in flr.run.cmds), 'nothing attached for a table that was not read'
    assert P.mounts.describe_sector(b'EFI PART' + b'\x00' * 504) == 'a GPT header (EFI PART)'
    assert P.mounts.describe_sector(b'\xeb\x63\x90' + b'\x00' * 509).startswith('other data: eb 63 90')


def _gpt_disk(disk_sectors, parts):
    """A GPT disk image (bytes up to the end of the partition table) with valid checksums."""
    import struct, zlib, uuid as _u
    ents = bytearray(128 * 128)
    for i, (first, last, tguid) in enumerate(parts):
        struct.pack_into('<16s16sQQ', ents, i * 128, _u.UUID(tguid).bytes_le, _u.uuid4().bytes_le, first, last)
    hdr = bytearray(92)
    struct.pack_into('<8sIIIIQQQQ16sQIII', hdr, 0, b'EFI PART', 0x10000, 92, 0, 0, 1, disk_sectors - 1, 34, disk_sectors - 34,
                     _u.uuid4().bytes_le, 2, 128, 128, zlib.crc32(bytes(ents)) & 0xffffffff)
    struct.pack_into('<I', hdr, 16, zlib.crc32(bytes(hdr)) & 0xffffffff)
    mbr = bytearray(512); mbr[510:512] = b'\x55\xaa'
    return bytes(mbr) + bytes(hdr) + bytes(420) + bytes(ents)


def test_a_gpt_that_sfdisk_refuses_for_a_short_image_is_read_directly(flr, monkeypatch):
    """container01: a 100,000,595,968-byte disk backed up as a 100,000,000,000-byte image. Its GPT
    claims more disk than the image has, so sfdisk falls back to the protective MBR; the checksums
    hold and every partition fits, so the proxy reads the table itself."""
    esp, linux = 'C12A7328-F81F-11D2-BA4B-00A0C93EC93B', '0FC63DAF-8483-4772-8E79-3D69D8477DE4'
    disk = _gpt_disk(195313664, [(2048, 2203647, esp), (2203648, 6397951, linux), (6397952, 195311615, linux)])
    pmbr = '{"partitiontable": {"label": "dos", "unit": "sectors", "partitions": [{"node": "/dev/nbd2p1", "start": 1, "size": 195312499, "type": "ee"}]}}'
    orig = flr.run.__call__
    def run(cmd, **kw):
        if cmd[0] == 'sfdisk':
            return types.SimpleNamespace(returncode=0, stdout=pmbr, stderr='')
        if cmd[0] == 'blockdev' and cmd[1] == '--getsize64':
            return types.SimpleNamespace(returncode=0, stdout='100000000000', stderr='')
        return orig(cmd, **kw)
    flr.mm.run = run
    flr.run.fstypes = {'p1': 'vfat', 'p2': 'ext4', 'p3': 'ext4'}
    monkeypatch.setattr(P.mounts.MountManager, '_read', staticmethod(lambda dev, off, n: disk[off:off + n]))
    m = flr.mm.mount({'uri': 'smb://nas/share/hcm'}, 'F/v_vm-1.chain', 0)
    assert [f['name'] for f in m.filesystems] == ['disk1-p1', 'disk1-p2', 'disk1-p3']
    loops = [c for c in flr.run.cmds if c[0] == 'losetup' and '--offset' in c]
    assert loops[0][loops[0].index('--offset') + 1] == str(2048 * 512)
    # a broken partition array is not trusted
    bad = bytearray(disk); bad[1024 + 40] ^= 0xFF
    assert P.mounts.parse_gpt(bytes(bad[512:1024]), lambda off, n: bytes(bad[off:off + n]), 100_000_000_000) is None
    # a partition beyond the image is left out, the others kept
    tight = P.mounts.parse_gpt(disk[512:1024], lambda off, n: disk[off:off + n], 6397952 * 512)
    assert [p['name'] for p in tight] == ['p1', 'p2']


BITLK_DUMP = """Info for BITLK device /dev/dm-3.
Version:        2
GUID:           0d2f9a6e-1111-4c4c-9b9b-123456789abc
Sector size:    512 [bytes]
Volume size:    49015734272 [bytes]
Created:        Sat Oct 31 15:02:11 2026
Description:    W11BTEST C: 31-10-2026
Cipher name:    aes
Cipher mode:    xts-plain64
Cipher key:     128 bits

Keyslots:
 0: VMK
        GUID: 9f8e7d6c-0000-4111-8222-333344445555
        Protection:     VMK protected with TPM
        Salt:           00112233445566778899aabbccddeeff
        Key data size:  44 [bytes]
 1: VMK
        GUID: 4a3b9c1d-2e5f-4071-8899-aabbccddeeff
        Protection:     VMK protected with recovery passphrase
        Salt:           ffeeddccbbaa99887766554433221100
        Key data size:  44 [bytes]
 2: FVEK
        Key data size:  44 [bytes]
"""


def test_bitlk_dump_gives_the_recovery_key_id_and_the_description():
    d = P.mounts.parse_bitlk_dump(BITLK_DUMP)
    assert d == {'key_ids': ['4A3B9C1D-2E5F-4071-8899-AABBCCDDEEFF'], 'description': 'W11BTEST C: 31-10-2026'}
    assert P.mounts.parse_bitlk_dump('') == {'key_ids': [], 'description': None}


def _crypt_run(flr, inner='ntfs', good='111111-222222-333333-444444-555555-666666-777777-888888'):
    """p2 is a BitLocker volume; cryptsetup opens it only with `good`, read on stdin."""
    flr.run.fstypes = {'p1': 'vfat', 'p2': 'BitLocker'}
    orig = flr.run.__call__
    seen = {'inputs': [], 'cmds': []}
    def run(cmd, **kw):
        seen['cmds'].append(cmd)
        if cmd[:2] == ['cryptsetup', 'open']:
            seen['inputs'].append(kw.get('input'))
            ok = kw.get('input') == good + '\n'
            return types.SimpleNamespace(returncode=0 if ok else 2, stdout='', stderr='' if ok else 'No key available with this passphrase.')
        if cmd[:2] == ['cryptsetup', 'bitlkDump']:
            return types.SimpleNamespace(returncode=0, stdout=BITLK_DUMP, stderr='')
        if cmd[:2] == ['dmsetup', 'info'] and cmd[-1].endswith('-open'):
            return types.SimpleNamespace(returncode=0, stdout='77', stderr='')
        if cmd[0] == 'blkid' and cmd[-1] == '/dev/dm-77':
            return types.SimpleNamespace(returncode=0, stdout=f'TYPE={inner}\nLABEL=Data\n', stderr='')
        return orig(cmd, **kw)
    flr.mm.run = run
    return seen, good


def test_a_bitlocker_volume_is_reported_locked_without_a_key(flr):
    _crypt_run(flr)
    m = flr.mm.mount({'uri': 'smb://nas/share/hcm'}, 'F/v_vm-1.chain', 0)
    assert [f['name'] for f in m.filesystems] == ['disk1-p1'], 'the unencrypted partition stays browsable'
    locked = m.public()['locked']
    assert [(v['name'], v['kind'], v['reason']) for v in locked] == [('disk1-p2', 'BitLocker', 'key needed')]
    assert locked[0]['key_ids'] == ['4A3B9C1D-2E5F-4071-8899-AABBCCDDEEFF'] and locked[0]['description'].startswith('W11BTEST C:')
    flr.mm.unmount(m.id)


def test_a_bitlocker_volume_opens_read_only_with_its_recovery_key(flr):
    seen, good = _crypt_run(flr)
    m = flr.mm.mount({'uri': 'smb://nas/share/hcm'}, 'F/v_vm-1.chain', 0, keys=['wrong-one', ' ' + good + ' '])
    assert [f['name'] for f in m.filesystems] == ['disk1-p1', 'disk1-p2'] and m.filesystems[1]['fstype'] == 'ntfs'
    assert m.locked == [] and m.keys == [], 'keys are dropped once the mount is made'
    opens = [c for c in seen['cmds'] if c[0] == 'cryptsetup']
    assert all(c[:4] == ['cryptsetup', 'open', '--readonly', '--type'] and c[4] == 'bitlk' for c in opens)
    assert seen['inputs'] == ['wrong-one\n', good + '\n'], 'keys go on stdin, tried in turn, trimmed'
    assert not any(good in ' '.join(c) for c in seen['cmds']), 'a key never appears on a command line'
    assert any(c[:3] == ['mount', '-t', 'ntfs3'] and c[-2] == '/dev/dm-77' for c in flr.run.cmds), 'the opened volume is mounted'
    flr.mm.unmount(m.id)
    removes = [c[-1] for c in flr.run.cmds if c[:2] == ['dmsetup', 'remove']]
    assert removes.index(next(r for r in removes if r.endswith('-open'))) < removes.index(next(r for r in removes if r.endswith('disk1-p2'))), \
        'the opened volume is closed before the snapshot under it'


def test_luks_opens_writable_on_the_private_view_so_lvm_inside_can_be_imported(flr):
    """Ubuntu's encrypted layout: LUKS holding LVM. vgimportclone writes the temporary VG name, so
    the LUKS volume opens writable on the copy-on-write view (never on the backup); BitLocker stays
    read-only."""
    seen, good = _crypt_run(flr, inner='LVM2_member')
    flr.run.fstypes = {'p1': 'vfat', 'p2': 'crypto_LUKS'}
    orig = flr.mm.run
    def run(cmd, **kw):
        if cmd[0] == 'pvs': return types.SimpleNamespace(returncode=0, stdout='  hcmflrabc\n', stderr='')
        if cmd[0] == 'lvs': return types.SimpleNamespace(returncode=0, stdout='  ubuntu-lv 9\n', stderr='')
        if cmd[0] == 'blkid' and cmd[-1] == '/dev/dm-9': return types.SimpleNamespace(returncode=0, stdout='TYPE=ext4\n', stderr='')
        return orig(cmd, **kw)
    flr.mm.run = run
    m = flr.mm.mount({'uri': 'smb://nas/share/hcm'}, 'F/v_vm-1.chain', 0, keys=[good])
    assert [f['name'] for f in m.filesystems] == ['disk1-p1', 'disk1-p2-ubuntu-lv']
    opens = [c for c in seen['cmds'] if c[:2] == ['cryptsetup', 'open']]
    assert opens and '--readonly' not in opens[0] and opens[0][2:4] == ['--type', 'luks']
    assert any(c[0] == 'vgimportclone' and '/dev/dm-77' in c for c in seen['cmds']), 'LVM is imported from the opened volume'
    flr.mm.unmount(m.id)


def test_partitions_empty_by_design_are_not_reported(flr):
    msr = '{"partitiontable": {"label": "gpt", "partitions": [{"start": 2048, "size": 32768, "type": "E3C9E316-0B5C-4DB8-817D-F92DF00215AE"}, {"start": 34816, "size": 3907584, "type": "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7"}]}}'
    orig = flr.run.__call__
    def run(cmd, **kw):
        if cmd[0] == 'sfdisk': return types.SimpleNamespace(returncode=0, stdout=msr, stderr='')
        if cmd[0] == 'blkid': return types.SimpleNamespace(returncode=0, stdout='' if cmd[-1] == '/dev/dm-1' else 'TYPE=ntfs\n', stderr='')
        return orig(cmd, **kw)
    flr.mm.run = run
    m = flr.mm.mount({'uri': 'smb://nas/share/hcm'}, 'F/v_vm-1.chain', 0)
    assert [f['name'] for f in m.filesystems] == ['disk1-p2'] and m.skipped == [], 'the Microsoft reserved partition is not a "not mounted" line'
    flr.mm.unmount(m.id)


def test_only_locked_volumes_and_a_wrong_key_give_a_locked_answer(flr):
    seen, good = _crypt_run(flr)
    flr.run.fstypes = {'p1': 'crypto_LUKS', 'p2': 'BitLocker'}
    with pytest.raises(P.mounts.LockedVolumes) as e:
        flr.mm.mount({'uri': 'smb://nas/share/hcm'}, 'F/v_vm-1.chain', 0, keys=['nope'])
    assert [(v['name'], v['kind'], v['reason']) for v in e.value.locked] == [('disk1-p1', 'LUKS', 'no key matched'),
                                                                            ('disk1-p2', 'BitLocker', 'no key matched')]
    assert 'key_ids' not in e.value.locked[0] and e.value.locked[1]['key_ids'] == ['4A3B9C1D-2E5F-4071-8899-AABBCCDDEEFF']
    assert 'nope' not in str(e.value)
    flr.run.dms = []                  # the fake numbers dm devices by creation; start again for the next mount
    app = P.api.create_app(flr.cfg, types.SimpleNamespace(backend=P.images.FileBackend(), list=lambda: [], get=lambda i: None, jobs={}), flr.mm)
    r = app.test_client().post('/mounts', json={'target': {'uri': 'smb://nas/share/hcm'}, 'chain_dir': 'F/v_vm-1.chain', 'seq': 0},
                               headers={'Authorization': 'Bearer t0k'})
    assert r.status_code == 422 and r.get_json()['locked'][0]['reason'] == 'key needed'
    r = app.test_client().post('/mounts', json={'target': {'uri': 'smb://nas/share/hcm'}, 'chain_dir': 'F/v_vm-1.chain', 'seq': 0, 'keys': 'x'},
                               headers={'Authorization': 'Bearer t0k'})
    assert r.status_code == 400


def test_lvm_member_is_imported_under_a_temporary_vg(flr):
    flr.run.fstypes = {'p1': 'vfat', 'p2': 'LVM2_member'}
    orig = flr.run.__call__
    def run(cmd, **kw):
        if cmd[0] == 'pvs': return types.SimpleNamespace(returncode=0, stdout='  hcmflrabc\n', stderr='')
        if cmd[0] == 'lvs': return types.SimpleNamespace(returncode=0, stdout='  root 9\n', stderr='')
        if cmd[0] == 'blkid' and cmd[-1] == '/dev/dm-9': return types.SimpleNamespace(returncode=0, stdout='TYPE=ext4\n', stderr='')
        return orig(cmd, **kw)
    flr.mm.run = run
    m = flr.mm.mount({'uri': 'smb://nas/share/hcm'}, 'F/v_vm-1.chain', 0)
    assert [f['name'] for f in m.filesystems] == ['disk1-p1', 'disk1-p2-root']
    assert any(c[:4] == ['mount', '-t', 'ext4', '-o'] and c[-2] == '/dev/dm-9' for c in flr.run.cmds), 'LV mounted via its kernel node'
    assert any(c[0] == 'vgimportclone' and c[1] == '--basevgname' and '--devices' in c for c in flr.run.cmds), 'the guest VG gets a temporary name, LVM sees only the copy'
    assert any(c[:2] == ['vgchange', '-ay'] and c[-1] == 'hcmflrabc' and '--devices' in c for c in flr.run.cmds)
    flr.mm.unmount(m.id)
    assert any(c[:2] == ['vgchange', '-an'] and c[-1] == 'hcmflrabc' for c in flr.run.cmds)


def test_idle_mounts_are_swept_and_api_routes_work(flr):
    import time
    app = P.api.create_app(flr.cfg, types.SimpleNamespace(backend=P.images.FileBackend(), list=lambda: [], get=lambda i: None, jobs={}), flr.mm)
    c = app.test_client(); H = {'Authorization': 'Bearer t0k'}
    r = c.post('/mounts', json={'target': {'uri': 'smb://nas/share/hcm'}, 'chain_dir': 'F/v_vm-1.chain', 'seq': 0}, headers=H)
    assert r.status_code == 201, r.get_json(); mid = r.get_json()['id']
    assert c.get(f'/mounts/{mid}/ls?path=/disk1-p2/etc', headers=H).get_json()['entries'][0]['name'] == 'hostname'
    f = c.get(f'/mounts/{mid}/file?path=/disk1-p2/etc/hosts', headers=H)
    assert f.status_code == 200 and f.data == b'127.0.0.1 localhost\n' and 'hosts' in f.headers['Content-Disposition']
    z = c.get(f'/mounts/{mid}/zip?paths=/disk1-p2/etc&name=etc.zip', headers=H)
    assert z.status_code == 200 and z.mimetype == 'application/zip' and len(z.data) > 100
    assert c.get(f'/mounts/{mid}/ls?path=/missing', headers=H).status_code == 404
    assert c.post('/mounts', json={'target': {'uri': 'smb://nas/share/hcm'}, 'chain_dir': 'F/v_vm-1.chain', 'seq': 7}, headers=H).status_code == 502
    flr.mm.mounts[mid].last_used -= 5
    assert flr.mm.sweep_idle() == 1 and c.get(f'/mounts/{mid}/ls', headers=H).status_code == 404


def _clone_device(flr, uuid, size=4 * MiB):
    """A hot-added clone as the kernel shows it: /dev/disk/by-id/virtio-<uuid[:8]>."""
    by_id = os.path.join(flr.cfg.dev_dir, 'disk', 'by-id'); os.makedirs(by_id, exist_ok=True)
    path = os.path.join(by_id, f'virtio-{uuid[:8]}')
    open(path, 'wb').truncate(size)
    return path


def test_clones_attached_to_the_proxy_mount_through_the_same_read_only_pipeline(flr):
    """The vulnerability scan reads a VM's inventory from a fresh snapshot's clones attached to the proxy:
    same partitions, same copy-on-write view, nothing from a target."""
    a, b = 'aaaa1111-0000-0000-0000-000000000000', 'bbbb2222-0000-0000-0000-000000000000'
    pa, pb = _clone_device(flr, a), _clone_device(flr, b)
    m = flr.mm.mount_devices([a, b], wait_seconds=1)
    assert [f['name'] for f in m.filesystems] == ['disk1-p1', 'disk1-p2', 'disk2-p1', 'disk2-p2']
    cmds = flr.run.cmds
    assert any(c[0] == 'sfdisk' and c[-1] == pa for c in cmds) and any(c[0] == 'sfdisk' and c[-1] == pb for c in cmds)
    assert all('--read-only' in c for c in cmds if c[0] == 'losetup' and pa in c or c[0] == 'losetup' and pb in c), 'clone opened read-only'
    assert any(c[0] == 'dmsetup' and c[1] == 'create' and ' snapshot /dev/loop' in c[-1] for c in cmds), 'copy-on-write overlay'
    fh, _, _ = flr.mm.open_file(m.id, '/disk2-p2/etc/hostname'); assert fh.read() == b'exptest\n'; fh.close()
    flr.mm.unmount(m.id)
    assert not flr.mounter.released, 'no target was acquired, so none is released'
    assert os.path.exists(pa), 'the clone itself is left alone (the backup service detaches it)'


def test_a_clone_that_never_appears_or_is_writable_is_refused(flr, monkeypatch):
    with pytest.raises(TimeoutError):
        flr.mm.mount_devices(['cccc3333-0000-0000-0000-000000000000'], wait_seconds=0.1)
    assert not flr.mm.mounts and not os.listdir(flr.mm.base), 'nothing left behind'
    d = 'dddd4444-0000-0000-0000-000000000000'; _clone_device(flr, d)
    monkeypatch.setattr(P.mounts.devices, 'is_read_only', lambda p: False)
    with pytest.raises(RuntimeError, match='writable'):
        flr.mm.mount_devices([d], wait_seconds=1)
    with pytest.raises(RuntimeError, match='no devices'):
        flr.mm.mount_devices([], wait_seconds=1)


def test_mount_route_takes_devices_instead_of_a_point(flr):
    app = P.api.create_app(flr.cfg, types.SimpleNamespace(backend=P.images.FileBackend(), list=lambda: [], get=lambda i: None, jobs={}), flr.mm)
    c = app.test_client(); H = {'Authorization': 'Bearer t0k'}
    u = 'eeee5555-0000-0000-0000-000000000000'; _clone_device(flr, u)
    r = c.post('/mounts', json={'devices': [u]}, headers=H)
    assert r.status_code == 201, r.get_json()
    mid = r.get_json()['id']
    assert c.get(f'/mounts/{mid}/file?path=/disk1-p2/etc/hosts', headers=H).data == b'127.0.0.1 localhost\n'
    assert c.delete(f'/mounts/{mid}', headers=H).status_code == 200
    for bad in ({'devices': []}, {'devices': 'x'}, {'devices': [1]}):
        assert c.post('/mounts', json=bad, headers=H).status_code == 400, bad


def test_what_is_missing_is_named_in_the_404(flr):
    app = P.api.create_app(flr.cfg, types.SimpleNamespace(backend=P.images.FileBackend(), list=lambda: [], get=lambda i: None, jobs={}), flr.mm)
    c = app.test_client(); H = {'Authorization': 'Bearer t0k'}
    mid = c.post('/mounts', json={'target': {'uri': 'smb://nas/share/hcm'}, 'chain_dir': 'F/v_vm-1.chain', 'seq': 0}, headers=H).get_json()['id']
    r = c.get(f'/mounts/{mid}/file?path=/disk1-p2/etc/gone.txt', headers=H)
    assert r.status_code == 404 and r.get_json()['error'] == 'file not found in this restore point: /disk1-p2/etc/gone.txt'
    r = c.get(f'/mounts/{mid}/ls?path=/disk1-p2/nope', headers=H)
    assert r.status_code == 404 and r.get_json()['error'] == 'directory not found in this restore point: /disk1-p2/nope'
    r = c.get('/mounts/0123abcd/file?path=/x', headers=H)
    assert r.status_code == 404 and r.get_json()['error'].startswith('mount 0123abcd not found: it was unmounted')


def test_a_file_named_outside_latin1_downloads_with_its_name(flr):
    """The raw name went into Content-Disposition; an HTTP header is Latin-1, so 'Rapport – Q3.docx' or
    'prijs €.txt' killed the response."""
    from urllib.parse import unquote
    app = P.api.create_app(flr.cfg, types.SimpleNamespace(backend=P.images.FileBackend(), list=lambda: [], get=lambda i: None, jobs={}), flr.mm)
    c = app.test_client(); H = {'Authorization': 'Bearer t0k'}
    mid = c.post('/mounts', json={'target': {'uri': 'smb://nas/share/hcm'}, 'chain_dir': 'F/v_vm-1.chain', 'seq': 0}, headers=H).get_json()['id']
    mp = next(f['mountpoint'] for f in flr.mm.mounts[mid].filesystems if f['name'] == 'disk1-p2')
    for name, fallback in (('Rapport – Q3.docx', 'Rapport  Q3.docx'), ('prijs €.txt', 'prijs .txt'), ('café "x".txt', 'cafe _x_.txt')):
        open(os.path.join(mp, name), 'wb').write(b'data')
        r = c.get('/mounts/%s/file' % mid, query_string={'path': f'/disk1-p2/{name}'}, headers=H)
        assert r.status_code == 200 and r.data == b'data'
        cd = r.headers['Content-Disposition']
        cd.encode('ascii')
        assert f'filename="{fallback}"' in cd, cd
        assert unquote(cd.split("filename*=UTF-8''", 1)[1]) == name
    z = c.get(f'/mounts/{mid}/zip', query_string={'paths': '/disk1-p2/etc', 'name': 'bestanden – €.zip'}, headers=H)
    assert z.status_code == 200 and "filename*=UTF-8''bestanden%20%E2%80%93%20%E2%82%AC.zip" in z.headers['Content-Disposition']


def test_a_zip_download_holds_one_piece_of_a_file_in_memory_not_the_whole_file(flr, monkeypatch):
    """zf.write() returns only after the whole file: its compressed form sat in the stream buffer (measured 96 MiB
    held for a 96 MiB file; a 20 GiB file OOM-killed the proxy). Entries are written in 1 MiB pieces now."""
    import io, zipfile
    m = flr.mm.mount({'uri': 'smb://nas/share/hcm'}, 'F/v_vm-1.chain', 0)
    mp = next(f['mountpoint'] for f in m.filesystems if f['name'] == 'disk1-p2')
    big = os.urandom(12 * MiB)                           # incompressible
    open(os.path.join(mp, 'etc', 'big.bin'), 'wb').write(big)
    peak = [0]
    real_write = P.mounts._StreamBuffer.write

    def spy(self, b):
        n = real_write(self, b)
        peak[0] = max(peak[0], sum(len(c) for c in self._chunks))
        return n
    monkeypatch.setattr(P.mounts._StreamBuffer, 'write', spy)
    data = b''.join(flr.mm.iter_zip(m.id, ['/disk1-p2/etc']))
    assert peak[0] < 3 * MiB, f'{peak[0]} bytes buffered'
    z = zipfile.ZipFile(io.BytesIO(data))
    assert z.testzip() is None and z.read('disk1-p2/etc/big.bin') == big and z.read('disk1-p2/etc/hostname') == b'exptest\n'
    assert z.getinfo('disk1-p2/etc/big.bin').compress_type == zipfile.ZIP_DEFLATED
    flr.mm.unmount(m.id)


@pytest.mark.parametrize('kind', ['zip', 'file', 'iso'])
def test_a_mount_that_is_still_streaming_is_neither_swept_nor_unmounted(flr, monkeypatch, kind):
    """last_used was only set when a download started: a zip, ISO or file that streamed longer than the idle limit
    was unmounted under it and arrived cut off without an error. DELETE during a download did the same."""
    import io, zipfile
    app = P.api.create_app(flr.cfg, types.SimpleNamespace(backend=P.images.FileBackend(), list=lambda: [], get=lambda i: None, jobs={}), flr.mm)
    c = app.test_client(); H = {'Authorization': 'Bearer t0k'}
    mid = c.post('/mounts', json={'target': {'uri': 'smb://nas/share/hcm'}, 'chain_dir': 'F/v_vm-1.chain', 'seq': 0}, headers=H).get_json()['id']
    mp = next(f['mountpoint'] for f in flr.mm.mounts[mid].filesystems if f['name'] == 'disk1-p2')
    for i in range(3):
        open(os.path.join(mp, 'etc', f'big{i}'), 'wb').write(os.urandom(3 * MiB))

    class FakeProc:                                      # genisoimage stand-in that reads the mount as it streams
        def __init__(self, cmd, **kw):
            self.stdout = io.BytesIO(open(os.path.join(mp, 'etc', 'big0'), 'rb').read()); self.stderr = io.BytesIO(b'')
        def wait(self, timeout=None): return 0
    monkeypatch.setattr(P.mounts.MountManager.iter_iso, '__defaults__', (1 << 20, FakeProc))   # popen=
    monkeypatch.setattr(flr.mm, 'iso_size', lambda m, p: 3 * MiB)
    url = {'zip': f'/mounts/{mid}/zip?paths=/disk1-p2/etc', 'file': f'/mounts/{mid}/file?path=/disk1-p2/etc/big0',
           'iso': f'/mounts/{mid}/iso?paths=/disk1-p2/etc'}[kind]
    r = c.get(url, headers=H, buffered=False)
    it = iter(r.response)
    got = [next(it)]                                     # the download has started ...
    flr.mm.mounts[mid].last_used -= 3600                 # ... and runs past the idle limit
    assert flr.mm.sweep_idle() == 0 and mid in flr.mm.mounts
    d = c.delete(f'/mounts/{mid}', headers=H)
    assert d.status_code == 409 and 'still running' in d.get_json()['error'] and mid in flr.mm.mounts
    got += list(it)
    r.close()
    data = b''.join(got)
    if kind == 'zip':
        assert len(zipfile.ZipFile(io.BytesIO(data)).namelist()) == 5
    else:
        assert data == open(os.path.join(mp, 'etc', 'big0'), 'rb').read()
    # the refused unmount happens once the download has ended
    assert flr.mm.mounts[mid].streams == 0 and flr.mm.sweep_idle() == 1 and mid not in flr.mm.mounts


def test_iso_command_size_and_stream(flr, monkeypatch):
    m = flr.mm.mount({'uri': 'smb://nas/share/hcm'}, 'F/v_vm-1.chain', 0)
    cmd = flr.mm.iso_command(m.id, ['/disk1-p2/etc', '/disk1-p2/etc/hosts'])
    assert cmd[0] == 'genisoimage' and '-graft-points' in cmd and cmd[-2].startswith('disk1-p2/etc=') and cmd[-1].startswith('disk1-p2/etc/hosts=')
    assert '-print-size' in flr.mm.iso_command(m.id, ['/disk1-p2/etc'], print_size=True)
    with pytest.raises(FileNotFoundError):
        flr.mm.iso_command(m.id, ['/disk1-p2/nope'])
    real = flr.mm.run
    def run(cmd, **kw):
        if cmd[0] == 'genisoimage': return types.SimpleNamespace(returncode=0, stdout='Total extents scheduled to be written = 182\n182\n', stderr='')
        return real(cmd, **kw)
    flr.mm.run = run
    assert flr.mm.iso_size(m.id, ['/disk1-p2/etc']) == 182 * 2048

    class FakeProc:
        def __init__(self, *a, **k): self.stdout = io.BytesIO(b'ISO' * 1000); self.stderr = io.BytesIO(b'')
        def wait(self, timeout=None): return 0
    import io
    data = b''.join(flr.mm.iter_iso(m.id, ['/disk1-p2/etc'], chunk=1024, popen=FakeProc))
    assert data == b'ISO' * 1000
    flr.mm.unmount(m.id)


def test_self_signed_certificate_and_fingerprint(tmp_path):
    import shutil
    if not shutil.which('openssl'):
        pytest.skip('openssl not installed')
    sys.path.insert(0, _PROXY)
    try:
        saved = sys.modules.pop('tls', None); tlsm = __import__('importlib').import_module('tls')
    finally:
        sys.path.pop(0); sys.modules.pop('tls', None)
        if saved: sys.modules['tls'] = saved
    crt, key = tlsm.ensure_self_signed(str(tmp_path / 'tls'))
    assert os.path.exists(crt) and os.path.exists(key) and (os.stat(key).st_mode & 0o777) == 0o600
    fp = tlsm.fingerprint(crt); assert fp and len(fp) == 64
    assert tlsm.ensure_self_signed(str(tmp_path / 'tls')) == (crt, key), 'kept across restarts'
    cfg = P.config.Config(data_dir=str(tmp_path), tls='off'); assert tlsm.context_for(cfg) == (None, None)
    cfg = P.config.Config(data_dir=str(tmp_path), tls='auto'); ctx, fp2 = tlsm.context_for(cfg); assert ctx == (crt, key) and fp2 == fp
    with pytest.raises(RuntimeError):
        tlsm.context_for(P.config.Config(data_dir=str(tmp_path), tls='cert', tls_cert='/nope.crt', tls_key='/nope.key'))


def test_a_connection_that_never_speaks_tls_does_not_freeze_the_api(tmp_path):
    """The handshake ran in werkzeug's single accept loop: one silent TCP connection (no token needed)
    made /health and every other route time out for as long as it stayed open."""
    import http.client, shutil, socket as _socket, ssl, subprocess
    if not shutil.which('openssl'):
        pytest.skip('openssl not installed')
    crt, key = str(tmp_path / 'p.crt'), str(tmp_path / 'p.key')
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-keyout', key, '-out', crt,
                    '-subj', '/CN=localhost'], check=True, capture_output=True)
    cfg = P.config.Config(api_token='t0k', data_dir=str(tmp_path / 'data'), backend='file')
    app = P.api.create_app(cfg, types.SimpleNamespace(backend=P.images.FileBackend(), list=lambda: [], get=lambda i: None, jobs={}))
    srv = P.api.start(app, 0, (crt, key), host='127.0.0.1')
    silent = _socket.create_connection(('127.0.0.1', srv.port))
    try:
        ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
        c = http.client.HTTPSConnection('127.0.0.1', srv.port, timeout=5, context=ctx)
        c.request('GET', '/health')
        r = c.getresponse()
        assert r.status == 200 and json.loads(r.read())['service'] == 'hcm-proxy'
        c.close()
        assert P.api._Handler.timeout, 'a silent connection must not hold its thread forever either'
    finally:
        silent.close()
        srv.shutdown(); srv.server_close()


# ---------------------------------------------------------------- stale nbd state (lab incident 2026-10-21)
def test_copy_intervals_closes_every_descriptor(tmp_path):
    src = tmp_path / 'src'; dst = tmp_path / 'dst'
    src.write_bytes(os.urandom(2 << 20)); dst.write_bytes(b'\0' * (2 << 20))
    before = len(os.listdir('/dev/fd'))
    for _ in range(5):
        P.copier.copy_intervals(str(src), str(dst), [{'lower': 0, 'upper': 1}], writers=2)
    assert len(os.listdir('/dev/fd')) == before       # the size probes used to leak one descriptor per call
    assert P.copier.size_of(str(src)) == 2 << 20 and P.copier.size_of(str(tmp_path / 'missing')) == 0


def test_nbd_backend_retires_a_slot_that_refuses_io(tmp_path, monkeypatch):
    pool = P.images.NbdPool(3, dev_dir=str(tmp_path))
    be = P.images.NbdBackend(pool)
    calls = []
    monkeypatch.setattr(be, '_connect', lambda slot, path, ro, cache=None: calls.append(('connect', slot)))
    monkeypatch.setattr(be, '_disconnect', lambda slot, strict: calls.append(('disconnect', slot, strict)))
    bad = {f'{tmp_path}/nbd0', f'{tmp_path}/nbd1'}

    def probe(slot):
        if slot in bad:
            raise OSError(5, 'Input/output error')
    monkeypatch.setattr(be, '_probe', probe)
    img = tmp_path / 'img.qcow2'; img.write_bytes(b'')
    with be._attached(str(img), False) as slot:
        assert slot == f'{tmp_path}/nbd2'
    assert pool.retired == [f'{tmp_path}/nbd0', f'{tmp_path}/nbd1'] and pool.free == 1
    assert ('disconnect', f'{tmp_path}/nbd0', False) in calls and ('disconnect', f'{tmp_path}/nbd2', True) in calls
    bad.add(f'{tmp_path}/nbd2')
    with pytest.raises(RuntimeError, match='every nbd slot'):
        with be._attached('img.qcow2', False):
            pass
    with pytest.raises(RuntimeError, match='retired'):
        pool.acquire()


def test_nbd_backend_releases_slot_when_connect_fails(tmp_path, monkeypatch):
    pool = P.images.NbdPool(1, dev_dir=str(tmp_path))
    be = P.images.NbdBackend(pool)

    def boom(slot, path, ro, cache=None):
        raise RuntimeError('qemu-nbd failed')
    calls = []
    monkeypatch.setattr(be, '_connect', boom)
    monkeypatch.setattr(be, '_disconnect', lambda slot, strict: calls.append((slot, strict)))
    with pytest.raises(RuntimeError, match='qemu-nbd'):
        with be._attached('img.qcow2', False):
            pass
    assert pool.free == 1 and not pool.retired
    assert calls == [(f'{tmp_path}/nbd0', False)], 'a connect that failed halfway is disconnected before the slot goes back'


def test_an_nbd_slot_that_may_still_be_connected_never_returns_to_the_pool(tmp_path, monkeypatch):
    """`qemu-nbd -c` timing out kills only the parent and may leave the device connected; a strict disconnect that
    fails leaves it connected for sure. Either slot went back to the pool as it was."""
    import subprocess
    pool = P.images.NbdPool(2, dev_dir=str(tmp_path))
    be = P.images.NbdBackend(pool)
    calls = []

    def timeout(slot, path, ro, cache=None):
        raise subprocess.TimeoutExpired(['qemu-nbd', '-c', slot], 120)
    monkeypatch.setattr(be, '_connect', timeout)
    monkeypatch.setattr(be, '_disconnect', lambda slot, strict: calls.append((slot, strict)))
    with pytest.raises(subprocess.TimeoutExpired):
        with be._attached('img.qcow2', True):
            pass
    assert calls == [(f'{tmp_path}/nbd0', False)] and pool.free == 2
    # the strict disconnect after use fails: the slot is retired, not released
    monkeypatch.setattr(be, '_connect', lambda slot, path, ro, cache=None: None)
    monkeypatch.setattr(be, '_probe', lambda slot: None)

    def strict_fails(slot, strict):
        if strict:
            raise RuntimeError('qemu-nbd -d failed (1)')
    monkeypatch.setattr(be, '_disconnect', strict_fails)
    with pytest.raises(RuntimeError, match='-d failed'):
        with be._attached('img.qcow2', True) as slot:
            pass
    assert pool.retired == [slot] and pool.free == 1


def test_a_hanging_udev_settle_does_not_skip_the_disconnect(tmp_path, monkeypatch):
    import subprocess
    be = P.images.NbdBackend(P.images.NbdPool(1, dev_dir=str(tmp_path)))
    ran = []

    def fake_run(cmd, **kw):
        ran.append(cmd[0])
        if cmd[0] == 'udevadm':
            raise subprocess.TimeoutExpired(cmd, 60)
        return types.SimpleNamespace(returncode=0, stdout='', stderr='')
    monkeypatch.setattr(P.images.subprocess, 'run', fake_run)
    monkeypatch.setattr(be, '_wait_server_gone', lambda slot: None)
    be._disconnect(f'{tmp_path}/nbd0', strict=True)
    assert 'qemu-nbd' in ran


def test_a_write_error_at_writeback_fails_the_image_after_the_nbd_server_is_gone(tmp_path, monkeypatch):
    """With --cache=unsafe nothing flushed the image: a writeback error (share full or dropped) went unseen and the
    job reported done with a checksum read from the page cache. The image is fsynced after the disconnect."""
    import errno
    pool = P.images.NbdPool(1, dev_dir=str(tmp_path))
    be = P.images.NbdBackend(pool)
    order = []
    monkeypatch.setattr(be, '_connect', lambda slot, path, ro, cache=None: None)
    monkeypatch.setattr(be, '_probe', lambda slot: None)
    monkeypatch.setattr(be, '_disconnect', lambda slot, strict: order.append('disconnect'))
    img = tmp_path / 'img.qcow2'; img.write_bytes(b'x')
    real_fsync = os.fsync

    def failing_fsync(fd):
        order.append('fsync')
        raise OSError(errno.ENOSPC, 'No space left on device')
    monkeypatch.setattr(P.images.os, 'fsync', failing_fsync)
    with pytest.raises(RuntimeError, match='img.qcow2 to the target failed.*No space left'):
        with be._attached(str(img), False):
            pass
    assert order == ['disconnect', 'fsync'] and pool.free == 1
    order.clear()
    with be._attached(str(img), True):                   # read-only attaches write nothing
        pass
    assert order == ['disconnect']
    monkeypatch.setattr(P.images.os, 'fsync', real_fsync)
    with be._attached(str(img), False):
        pass


def test_mount_manager_cleans_leftovers_of_a_previous_life(tmp_path):
    cfg = types.SimpleNamespace(data_dir=str(tmp_path))
    base = str(tmp_path / 'flr')
    outputs = {'vgs': ' hcmflr12ab \n ubuntu-vg\n', 'dmsetup': 'hcmflr-12ab-sda2\t(252:3)\nubuntu--vg-ubuntu--lv\t(252:0)\n',
               'losetup': f'/dev/loop7: []: (/dev/nbd3), offset 1048576\n/dev/loop8: [64512]:17 ({base}/12ab/cow-sda2)\n/dev/loop0: [64512]:1 (/var/lib/snapd/x.snap)\n'}
    cmds = []

    def run(cmd, capture_output=True, text=True, timeout=600):
        cmds.append(cmd)
        return types.SimpleNamespace(returncode=0, stdout=outputs.get(cmd[0], ''), stderr='')
    mm = P.mounts.MountManager(cfg, P.images.FileBackend(), types.SimpleNamespace(release=lambda u: None), run=run)
    os.makedirs(os.path.join(base, '12ab', 'mnt'), exist_ok=True)
    n = mm.cleanup_leftovers()
    assert n['vgs'] == 1 and n['dm'] == 1 and n['loops'] == 2
    assert ['vgchange', '-an', 'hcmflr12ab'] in cmds and ['dmsetup', 'remove', '--noudevsync', '--retry', 'hcmflr-12ab-sda2'] in cmds
    assert ['losetup', '-d', '/dev/loop7'] in cmds and ['losetup', '-d', '/dev/loop8'] in cmds and ['losetup', '-d', '/dev/loop0'] not in cmds
    assert not os.path.exists(os.path.join(base, '12ab'))


def test_backup_honours_the_chain_dir_named_by_the_service(stack):
    """Two fulls of one VM land in two directories: the service names each chain; '..' is refused."""
    H = {'Authorization': 'Bearer t0k'}
    (stack.dev / 'virtio-eeee4444').write_bytes(b'E' * MiB)
    req = {'target': {'uri': 'nfs://nas/export'}, 'folder': 'F', 'vm': {'uuid': 'vm-e', 'name': 'e'}, 'point': {'kind': 'full', 'seq': 0},
           'chain_dir': 'F/e_vm-e_20261021-190000.chain',
           'devices': [{'uuid': 'disk-e', 'type': 'VIRTIO_DISK', 'clone_uuid': 'eeee4444-0000-0000-0000-000000000000', 'size': MiB, 'map': [{'lower': 0, 'upper': 0}]}]}
    j = _wait(stack, stack.client.post('/jobs/backup', json=req, headers=H).get_json()['id'])
    assert j['state'] == 'done', j
    root = os.path.join(stack.mounter.root, P.targets.parse_uri(req['target']['uri']).key)
    assert os.path.exists(os.path.join(root, 'F', 'e_vm-e_20261021-190000.chain', 'base', 'disk-e.qcow2'))
    assert not os.path.exists(os.path.join(root, 'F', 'e_vm-e.chain'))
    j2 = _wait(stack, stack.client.post('/jobs/backup', json=dict(req, chain_dir='F/e_vm-e_20261021-190500.chain'), headers=H).get_json()['id'])
    assert j2['state'] == 'done', j2                      # a second full of the same VM: its own directory, no 'already exists'
    j3 = _wait(stack, stack.client.post('/jobs/backup', json=dict(req, chain_dir='../escape.chain'), headers=H).get_json()['id'])
    assert j3['state'] == 'failed' and 'relative' in j3['error']


# ----------------------------------------------------------------------------- SDK rules (2026-10-22 audit)
def test_hole_is_recognised_in_both_wire_forms():
    """v2 spec says the string enum; clusters up to 9.7 send the integer through a REST conversion bug."""
    assert P.copier.is_hole({'differentHow': 'TO_IS_HOLE'}) and P.copier.is_hole({'differentHow': 1}) and P.copier.is_hole({'differentHow': '1'})
    assert not P.copier.is_hole({'differentHow': 'ADDRESS_CHANGED'}) and not P.copier.is_hole({'differentHow': 0}) and not P.copier.is_hole({})
    assert [c[2] for c in P.copier._chunks([{'lower': 0, 'upper': 0, 'differentHow': 0}, {'lower': 1, 'upper': 1, 'differentHow': 1}])] == [False, True]


def test_resized_device_gets_a_full_inside_a_delta_point(stack):
    """A device flagged `full` by the service (its capacity changed) is written without a backing
    file even though the previous point has an image of it: the whole allocation map is copied and
    nothing reads through to the old, differently sized image."""
    H = {'Authorization': 'Bearer t0k'}
    disk = 'd0dd5d2c-9c7a-44ec-b6bc-d4ce06bb204d'
    src_a = stack.dev / 'virtio-aaaa1111'; _random_file(str(src_a), 4, 1)
    req = {'target': {'uri': 'smb://nas/share/hcm', 'username': 'u', 'password': 'p'}, 'folder': 'Amsterdam', 'chain_dir': 'Amsterdam/r.chain',
           'vm': {'uuid': '3cf115a9-1111-4111-8111-111111111111', 'name': 'exptest'}, 'point': {'kind': 'full', 'seq': 0}, 'plan_id': 4, 'run_id': 30,
           'devices': [{'uuid': disk, 'type': 'VIRTIO_DISK', 'clone_uuid': 'aaaa1111-0000-0000-0000-000000000000', 'size': 4 * MiB, 'map': [{'lower': 0, 'upper': 3}]}],
           'definition': {'name': 'exptest'}}
    assert _wait(stack, stack.client.post('/jobs/backup', json=req, headers=H).get_json()['id'])['state'] == 'done'
    # the disk grew to 6 MiB; the service sends the allocation map (blocks 0 and 5 hold data) with full=True
    src_b = stack.dev / 'virtio-cccc3333'; _random_file(str(src_b), 6, 2)
    with open(str(src_b), 'r+b') as fh:
        fh.seek(MiB); fh.write(bytes(4 * MiB))
    amap = [{'lower': 0, 'upper': 0}, {'lower': 5, 'upper': 5}]
    req2 = dict(req, point={'kind': 'delta', 'seq': 1, 'previous_seq': 0}, run_id=31,
                devices=[{'uuid': disk, 'type': 'VIRTIO_DISK', 'clone_uuid': 'cccc3333-0000-0000-0000-000000000000', 'size': 6 * MiB, 'map': amap, 'full_map': amap, 'full': True}])
    j = _wait(stack, stack.client.post('/jobs/backup', json=req2, headers=H).get_json()['id'])
    assert j['state'] == 'done', j
    chain = os.path.join(stack.mounter.root, P.targets.parse_uri(req['target']['uri']).key, 'hcm', 'Amsterdam', 'r.chain')
    img = open(os.path.join(chain, 'delta-0001', f'{disk}.qcow2'), 'rb').read(); b = open(str(src_b), 'rb').read()
    assert len(img) == 6 * MiB and img == b, 'the image is the resized device, not the old image with a patch on top'
    pm = json.load(open(os.path.join(chain, 'delta-0001', 'manifest.json')))
    assert pm['devices'][0]['full'] is True and j['result']['devices'][0]['full'] is True


def test_backup_runs_the_self_check_first(stack, monkeypatch):
    """A reader whose qemu cannot write a correct delta fails before any device is read."""
    H = {'Authorization': 'Bearer t0k'}
    monkeypatch.setattr(stack.engine.backend, 'selfcheck', lambda workdir: (_ for _ in ()).throw(RuntimeError('proxy self-check failed, this host cannot write a correct delta')))
    req = {'target': {'uri': 'smb://nas/share/hcm', 'username': 'u', 'password': 'p'}, 'folder': 'Amsterdam', 'vm': {'uuid': 'x', 'name': 'exptest'},
           'point': {'kind': 'full', 'seq': 0}, 'devices': [{'uuid': 'd', 'type': 'VIRTIO_DISK', 'clone_uuid': 'zzzz9999-0000-0000-0000-000000000000', 'size': MiB, 'map': [{'lower': 0, 'upper': 0}]}],
           'definition': {}}
    j = _wait(stack, stack.client.post('/jobs/backup', json=req, headers=H).get_json()['id'])
    assert j['state'] == 'failed' and 'self-check failed' in j['error']
    assert P.identity.identity(stack.cfg, 'file', None)['capabilities']['full_flag'] is True


def _hand_made_chain(stack, target_uri, rel_chain, point_files):
    """chain.json + one point dir per entry of point_files ({dir: {file: bytes}}) with manifests."""
    root = stack.mounter.acquire(target_uri, None, None)
    chain_dir = os.path.join(root, rel_chain)
    points = []
    for seq, (d, files) in enumerate(point_files.items()):
        pd = os.path.join(chain_dir, d); os.makedirs(pd, exist_ok=True)
        devs = []
        for name, data in files.items():
            with open(os.path.join(pd, name), 'wb') as fh:
                fh.write(data)
            # size is the device's virtual size in a real manifest, not the file's: 100 MiB here
            devs.append({'uuid': name.split('.')[0], 'type': 'VIRTIO_DISK', 'file': name, 'size': 100 * MiB, 'sha256': P.manifest.sha256_file(os.path.join(pd, name))})
        P.manifest.write_json(os.path.join(pd, 'manifest.json'), {'kind': 'full' if seq == 0 else 'delta', 'seq': seq, 'dir': d, 'devices': devs})
        points.append({'kind': 'full' if seq == 0 else 'delta', 'seq': seq, 'dir': d, 'previous_seq': seq - 1 if seq else None})
    P.manifest.save_chain(chain_dir, {'vm': {'uuid': 'v', 'name': 'vm'}, 'points': points})
    return chain_dir


def test_verify_upto_seq_reports_progress_and_names_the_corrupt_file(stack):
    H = {'Authorization': 'Bearer t0k'}
    target = {'uri': 'smb://nas/share/hcm'}
    chain_dir = _hand_made_chain(stack, target['uri'], 'Amsterdam/vm_v.chain',
                                 {'base': {'disk.qcow2': os.urandom(2 * MiB), 'nvram-n.qcow2': b'N' * 4096},
                                  'delta-0001': {'disk.qcow2': os.urandom(MiB)},
                                  'delta-0002': {'disk.qcow2': os.urandom(MiB)}})
    # damage the newest delta after the fact
    with open(os.path.join(chain_dir, 'delta-0002', 'disk.qcow2'), 'r+b') as fh:
        fh.seek(1000); fh.write(b'XXXX')
    # a restore of seq 1 checks base + delta-0001 only and passes
    v = _wait(stack, stack.client.post('/jobs/verify', json={'target': target, 'chain_dir': 'Amsterdam/vm_v.chain', 'upto_seq': 1}, headers=H).get_json()['id'])
    assert v['state'] == 'done' and v['result']['ok'] and set(v['result']['points']) == {'base', 'delta-0001'}
    assert v['result']['bytes'] == 3 * MiB + 4096 and v['progress'] == {'points_total': 2, 'points_done': 2, 'bytes_total': 3 * MiB + 4096, 'bytes_done': 3 * MiB + 4096}
    assert v['result']['points']['base']['bytes'] == 2 * MiB + 4096
    # the whole chain fails on the damaged file, which is named
    v = _wait(stack, stack.client.post('/jobs/verify', json={'target': target, 'chain_dir': 'Amsterdam/vm_v.chain'}, headers=H).get_json()['id'])
    assert v['state'] == 'done' and not v['result']['ok']
    assert v['result']['points']['delta-0002'] == {'ok': False, 'checked': 1, 'mismatches': ['disk.qcow2: checksum differs'], 'bytes': MiB}
    assert v['result']['points']['delta-0001']['ok'] and v['progress']['points_done'] == 3
    # a single point by seq still works; a missing file is reported as such
    os.unlink(os.path.join(chain_dir, 'base', 'nvram-n.qcow2'))
    v = _wait(stack, stack.client.post('/jobs/verify', json={'target': target, 'chain_dir': 'Amsterdam/vm_v.chain', 'seq': 0}, headers=H).get_json()['id'])
    assert list(v['result']['points']) == ['base'] and v['result']['points']['base']['mismatches'] == ['nvram-n.qcow2: missing']
    # an empty selection is not "ok"
    v = _wait(stack, stack.client.post('/jobs/verify', json={'target': target, 'chain_dir': 'Amsterdam/vm_v.chain', 'seq': 7}, headers=H).get_json()['id'])
    assert v['state'] == 'done' and v['result'] == {'ok': False, 'points': {}, 'bytes': 0, 'duration_s': v['result']['duration_s'], 'healed': []}


def test_sha256_file_progress_and_cancel(tmp_path):
    f = tmp_path / 'f'; f.write_bytes(b'a' * 5000)
    seen = []
    assert P.manifest.sha256_file(str(f), chunk=2048, progress=seen.append) == __import__('hashlib').sha256(b'a' * 5000).hexdigest()
    assert seen == [2048, 4096, 5000]
    with pytest.raises(RuntimeError):
        P.manifest.sha256_file(str(f), chunk=2048, cancelled=lambda: True)


def test_nbd_backend_options_reach_qemu(tmp_path, monkeypatch):
    """lazy refcounts go into qemu-img create, the cache mode into qemu-nbd -c; per-call overrides
    (the bench job) win over the backend's settings; read-only attaches stay writeback."""
    calls = []
    monkeypatch.setattr(P.images, '_run', lambda cmd, timeout=3600: calls.append(cmd) or '')
    be = P.images.NbdBackend(P.images.NbdPool(1, str(tmp_path)), lazy_refcounts=True, cache='unsafe')
    assert be.options == {'lazy_refcounts': True, 'cache': 'unsafe'}
    be.create(str(tmp_path / 'a.qcow2'), 4 * MiB)
    assert calls[-1][:7] == ['qemu-img', 'create', '-q', '-f', 'qcow2', '-o', 'cluster_size=1M,lazy_refcounts=on']
    be.create(str(tmp_path / 'b.qcow2'), 4 * MiB, lazy_refcounts=False)
    assert calls[-1][6] == 'cluster_size=1M'
    monkeypatch.setattr(be, '_probe', lambda slot: None)
    monkeypatch.setattr(be, 'sys_block', str(tmp_path / 'sys'))
    (tmp_path / 'sys' / 'nbd0').mkdir(parents=True); (tmp_path / 'sys' / 'nbd0' / 'size').write_text('8192')
    be._connect(f'{tmp_path}/nbd0', 'x.qcow2', readonly=False)
    assert '--cache=unsafe' in calls[-1]
    be._connect(f'{tmp_path}/nbd0', 'x.qcow2', readonly=False, cache='none')
    assert '--cache=none' in calls[-1]
    be._connect(f'{tmp_path}/nbd0', 'x.qcow2', readonly=True)
    assert '--cache=writeback' in calls[-1] and '-r' in calls[-1]
    assert P.images.NbdBackend(P.images.NbdPool(1, str(tmp_path)), cache='bogus').cache == 'writeback'
    assert P.images.make_backend('nbd', 2, str(tmp_path), lazy_refcounts=True, cache='none').options == {'lazy_refcounts': True, 'cache': 'none'}
    cfg = P.config.Config(api_token='', data_dir=str(tmp_path), host_net=str(tmp_path))
    assert cfg.qcow2_lazy_refcounts is True and cfg.nbd_cache == 'unsafe', 'measured defaults (Lab 241 → CIFS: 75 vs 38 MiB/s)'


def test_bench_job_measures_plain_on_the_file_backend_and_cleans_up(stack):
    H = {'Authorization': 'Bearer t0k'}
    target = {'uri': 'smb://nas/share/hcm'}
    assert stack.client.post('/jobs/bench', json={}, headers=H).status_code == 400
    j = _wait(stack, stack.client.post('/jobs/bench', json={'target': target, 'size_mib': 4, 'modes': ['plain', 'nbd', 'nbd_read', 'bogus']}, headers=H).get_json()['id'], timeout=60)
    assert j['state'] == 'done', j
    r = j['result']
    assert r['size_mib'] == 16 and r['writers'] == 2 and r['backend'] == 'file', 'size is clamped to 16 MiB at least'
    assert r['modes']['plain']['bytes'] == 16 * MiB and r['modes']['plain']['mib_s'] > 0 and r['modes']['plain']['seconds'] > 0
    assert r['modes']['nbd'] == {'skipped': 'needs the nbd backend'} and r['modes']['nbd_read'] == {'skipped': 'needs the nbd backend'}
    assert 'bogus' not in r['modes']
    assert j['progress']['modes_done'] == 3 and j['progress']['bytes_done'] == j['progress']['bytes_total'] == 3 * 16 * MiB
    root = stack.mounter.acquire(target['uri'], None, None)
    assert not os.path.exists(os.path.join(root, '_bench')), 'the bench directory is removed from the target'
    assert not [f for f in os.listdir(stack.cfg.data_dir) if f.startswith('bench-')], 'source and scratch files removed'
    j = _wait(stack, stack.client.post('/jobs/bench', json={'target': target, 'modes': ['bogus']}, headers=H).get_json()['id'])
    assert j['state'] == 'failed' and 'no known modes' in j['error']
    ident = stack.client.get('/identity', headers=H).get_json()
    assert 'bench' in ident['capabilities']['jobs'] and ident['options'] == {'lazy_refcounts': True, 'nbd_cache': 'unsafe', 'writers': 2}


def test_bench_restore_profile_is_selected_and_skips_without_nbd(stack):
    H = {'Authorization': 'Bearer t0k'}
    j = _wait(stack, stack.client.post('/jobs/bench', json={'target': {'uri': 'smb://nas/share/hcm'}, 'size_mib': 16, 'profile': 'restore'}, headers=H).get_json()['id'], timeout=60)
    assert j['state'] == 'done', j
    assert set(j['result']['modes']) == set(P.bench.RESTORE_MODES) == set(P.bench.READ_MODES)   # json sorts keys
    assert all(v == {'skipped': 'needs the nbd backend'} for v in j['result']['modes'].values())


def test_nbd_stage_into_runs_one_convert_with_direct_io_and_reports_progress(tmp_path, monkeypatch):
    import subprocess as sp
    cmds = []

    class _Proc:
        def __init__(self, cmd, **kw):
            cmds.append(cmd); self.returncode = 0
            import io
            self.stdout = io.StringIO('    (0.00/100%)\r    (50.00/100%)\r    (100.00/100%)\r')
            self.stderr = io.StringIO('')
        def wait(self, timeout=None): return 0
        def terminate(self): pass
    monkeypatch.setattr(P.images.subprocess, 'Popen', _Proc)
    be = P.images.NbdBackend(P.images.NbdPool(1, str(tmp_path)))
    monkeypatch.setattr(be, 'virtual_size', lambda p: 4 * MiB)
    img = tmp_path / 'p.qcow2'; img.write_bytes(bytes(4 * MiB)); dev = tmp_path / 'dev'; dev.write_bytes(bytes(4 * MiB))
    seen = []
    n = be.stage_into(str(img), str(dev), [{'lower': 0, 'upper': 2}], 4, progress=lambda d, t: seen.append((d, t)))
    assert n == 3 * MiB and seen[-1] == (3 * MiB, 3 * MiB) and (3 * MiB // 2, 3 * MiB) in seen
    c = cmds[0]
    assert c[:2] == ['qemu-img', 'convert'] and '-n' in c and '--target-is-zero' in c and ['-t', 'none'] == c[c.index('-t'):c.index('-t') + 2]
    assert c[c.index('-m') + 1] == '16' and '-W' in c and c[-2:] == [str(img), str(dev)]
    # a device smaller than the image falls back to the copier through nbd (older chains)
    small = tmp_path / 'small'; small.write_bytes(bytes(2 * MiB))
    called = []
    import contextlib
    @contextlib.contextmanager
    def ro(path, cache=None):
        called.append(path); yield str(img)
    monkeypatch.setattr(be, 'open_readonly', ro)
    be.stage_into(str(img), str(small), [{'lower': 0, 'upper': 0}], 4)
    assert called == [str(img)] and len(cmds) == 1
    # a failing convert is an error with qemu's message
    class _Bad(_Proc):
        def __init__(self, cmd, **kw):
            super().__init__(cmd); self.returncode = 1
            import io; self.stderr = io.StringIO('qemu-img: Could not open')
    monkeypatch.setattr(P.images.subprocess, 'Popen', _Bad)
    with pytest.raises(RuntimeError, match='Could not open'):
        be.stage_into(str(img), str(dev), [{'lower': 0, 'upper': 0}], 4)


# ----------------------------------------------------------------------------- image update hook
def test_update_hook_takes_a_pushed_image(tmp_path):
    drop = tmp_path / 'update'; drop.mkdir()
    cfg = P.config.Config(api_token='t0k', data_dir=str(tmp_path / 'data'), dev_dir=str(tmp_path / 'dev'), backend='file', update_dir=str(drop))
    engine = P.jobs.Engine(cfg, P.images.FileBackend(), _FakeMounter(str(tmp_path / 'targets')))
    client = P.api.create_app(cfg, engine).test_client()
    H = {'Authorization': 'Bearer t0k'}
    assert client.get('/identity', headers=H).get_json()['capabilities']['update'] is True
    assert client.post('/update', data=b'x', headers=H).status_code == 400, 'the tag is required'
    assert client.post('/update', data=b'', headers={**H, 'X-Image-Tag': 't'}).status_code == 400, 'a body is required'
    r = client.post('/update', data=b'tarball bytes', headers={**H, 'X-Image-Tag': 'hcm-proxy:0.5.0'})
    assert r.status_code == 202 and r.get_json() == {'accepted': True, 'tag': 'hcm-proxy:0.5.0', 'bytes': 13}
    assert (drop / 'image.tar').read_bytes() == b'tarball bytes' and (drop / 'image.tag').read_text() == 'hcm-proxy:0.5.0\n'
    import time as _t
    for _ in range(60):
        if (drop / 'ready').exists(): break
        _t.sleep(0.1)
    assert (drop / 'ready').exists(), 'the marker is armed after the answer, so the host restart cannot cut the answer off'
    assert not (drop / 'image.tar.part').exists()


def test_an_image_larger_than_the_body_limit_still_gets_through(tmp_path):
    """Proxy 0.8.0 caps request bodies at 8 MiB; the image push (hundreds of MiB) must not be capped, or no proxy
    on that version could ever be updated by HyperCore Manager again."""
    drop = tmp_path / 'update'; drop.mkdir()
    cfg = P.config.Config(api_token='t0k', data_dir=str(tmp_path / 'data'), dev_dir=str(tmp_path / 'dev'), backend='file', update_dir=str(drop))
    engine = P.jobs.Engine(cfg, P.images.FileBackend(), _FakeMounter(str(tmp_path / 'targets')))
    client = P.api.create_app(cfg, engine).test_client()
    H = {'Authorization': 'Bearer t0k'}
    big = b'i' * (9 << 20)
    assert client.post('/keys/import', data=big, headers={**H, 'Content-Type': 'application/json'}).status_code == 413, 'other routes keep the cap'
    r = client.post('/update', data=big, headers={**H, 'X-Image-Tag': 'hcm-proxy:0.8.1'})
    assert r.status_code == 202 and r.get_json()['bytes'] == len(big)
    import time as _t
    for _ in range(60):
        if (drop / 'ready').exists(): break
        _t.sleep(0.1)
    assert (drop / 'image.tar').stat().st_size == len(big)


def test_update_hook_absent_without_a_directory(stack):
    H = {'Authorization': 'Bearer t0k'}
    assert stack.client.get('/identity', headers=H).get_json()['capabilities']['update'] is False
    r = stack.client.post('/update', data=b'x', headers={**H, 'X-Image-Tag': 't'})
    assert r.status_code == 501 and 'no update hook' in r.get_json()['error']


# ----------------------------------------------------------------------------- support bundle
def test_support_bundle_has_logs_jobs_mounts_and_system_state_without_secrets(tmp_path):
    import zipfile, io
    logs = tmp_path / 'data' / 'logs'; logs.mkdir(parents=True)
    (logs / 'proxy.log').write_text('{"message": "disk1-p1 not mounted: ext4 mount failed"}\n')
    (logs / 'proxy.log.1').write_text('older\n')
    cfg = P.config.Config(api_token='s3cret-token', data_dir=str(tmp_path / 'data'), backend='file')
    jobs = [{'id': 'j1', 'kind': 'backup', 'state': 'error', 'error': 'boom',
             'params': {'target': {'uri': 'smb://nas/share', 'username': 'bk', 'password': 'hunter2'}}}]
    seen = []
    def run(cmd, **kw):
        seen.append(cmd[0])
        if cmd[0] == 'dmesg':
            return types.SimpleNamespace(returncode=0, stdout='[Sat Oct 31] EXT4-fs (dm-3): unsupported feature\n', stderr='')
        if cmd[0] == 'ps':
            raise FileNotFoundError('ps')
        return types.SimpleNamespace(returncode=0, stdout=f'{cmd[0]} output\n', stderr='')
    data = P.support.bundle(cfg, {'version': '0.5.1', 'hostname': 'px'}, jobs, [{'id': 'm1', 'skipped': [{'name': 'disk1-p1', 'reason': 'x'}]}], run=run)
    z = zipfile.ZipFile(io.BytesIO(data))
    names = set(z.namelist())
    assert {'proxy.json', 'jobs.json', 'mounts.json', 'logs/proxy.log', 'logs/proxy.log.1', 'system/dmesg.txt', 'system/lsblk.txt'} <= names
    assert 'EXT4-fs (dm-3)' in z.read('system/dmesg.txt').decode()
    assert 'not run' in z.read('system/ps.txt').decode(), 'a missing tool is noted, not fatal'
    everything = b''.join(z.read(n) for n in names).decode()
    assert 's3cret-token' not in everything and 'hunter2' not in everything, 'no secrets in the bundle'
    assert json.loads(z.read('jobs.json'))[0]['params']['target'] == {'uri': 'smb://nas/share', 'username': 'bk', 'password': '***'}
    assert json.loads(z.read('mounts.json'))[0]['skipped'][0]['name'] == 'disk1-p1'


def _fake_proc(root, procs):
    """procs: (pid, comm, state, ppid, threads, cmdline)"""
    for pid, comm, state, ppid, threads, cmd in procs:
        d = root / str(pid); d.mkdir(parents=True)
        rest = [state, str(ppid)] + ['0'] * 15 + [str(threads), '0', '0', '0', '2560']   # f[17] threads, f[21] rss pages
        (d / 'stat').write_text(f'{pid} ({comm}) ' + ' '.join(rest) + '\n')
        (d / 'cmdline').write_text('\0'.join(cmd.split()) if cmd else '')
    (root / 'sys' / 'kernel').mkdir(parents=True)
    (root / 'sys' / 'kernel' / 'threads-max').write_text('31318\n')
    (root / 'sys' / 'kernel' / 'pid_max').write_text('4194304\n')
    (root / 'loadavg').write_text('0.10 0.20 0.30 2/4911 812\n')
    (root / 'self').mkdir()
    (root / 'self' / 'limits').write_text('Limit  Soft  Hard  Units\nMax processes  15659  15659  processes\nMax open files 1024 4096 files\n')


def test_support_bundle_counts_zombies_and_reads_every_task_limit(tmp_path):
    """0.5.4 ran out of threads after ~1000 jobs and the bundle could not say why: no procps, no cgroup
    numbers. processes.txt and limits.txt read /proc and the cgroup files directly."""
    import zipfile, io
    proc = tmp_path / 'proc'
    _fake_proc(proc, [(1, 'tini', 'S', 0, 1, '/usr/bin/tini -- python proxy.py'),
                      (7, 'python', 'S', 1, 9, 'python proxy.py'),
                      (40, 'qemu-nbd', 'Z', 1, 1, ''), (41, 'qemu-nbd', 'Z', 1, 1, ''),
                      (42, 'ntfs-3g', 'Z', 1, 1, ''), (50, 'qemu-nbd', 'S', 1, 3, 'qemu-nbd -c /dev/nbd3 -r x.qcow2')])
    table = P.support.process_table(str(proc))
    assert 'processes: 6   threads: 16' in table and 'states: S=3, Z=3' in table
    assert 'zombies: qemu-nbd (parent 1) x2, ntfs-3g (parent 1) x1' in table
    assert 'qemu-nbd -c /dev/nbd3 -r x.qcow2' in table and '[qemu-nbd]' in table, 'a zombie has no cmdline: its name stands in'
    own = tmp_path / 'cg'; own.mkdir()
    (own / 'pids.current').write_text('4900\n'); (own / 'pids.max').write_text('max\n'); (own / 'memory.max').write_text('1073741824\n')
    host = tmp_path / 'host'
    scope = host / 'system.slice' / 'docker-9a59ab723977ffff.scope'; scope.mkdir(parents=True)
    (scope / 'pids.current').write_text('4900\n'); (scope / 'pids.max').write_text('4915\n')
    (host / 'system.slice' / 'pids.current').write_text('5200\n')
    limits = P.support.task_limits(str(proc), str(own), str(host), container_id='9a59ab723977')
    assert 'threads-max = 31318' in limits and 'pid_max = 4194304' in limits and '2/4911' in limits
    assert 'Max processes  15659' in limits and 'Max open files' not in limits
    assert 'pids.current = 4900' in limits and 'memory.max = 1073741824' in limits
    (own / 'memory.events').write_text('low 0\nhigh 0\nmax 812\noom 0\noom_kill 0\n')
    (own / 'memory.stat').write_text('anon 41943040\nfile 1006632960\nkernel 2097152\n')
    limits = P.support.task_limits(str(proc), str(own), str(host), container_id='9a59ab723977')
    assert 'memory.events = low 0, high 0, max 812, oom 0, oom_kill 0' in limits, 'a full cache is not an OOM'
    assert 'memory.stat = anon 41943040, file 1006632960' in limits and 'kernel 2097152' not in limits
    i = limits.index('host cgroup /system.slice/docker-9a59ab723977ffff.scope:')
    assert 'pids.max = 4915' in limits[i:] and 'host cgroup /system.slice:' in limits[i:] and 'host cgroup /:' in limits[i:]
    assert 'no directory naming' in P.support.task_limits(str(proc), str(own), str(host), container_id='nothere')
    cfg = P.config.Config(api_token='t', data_dir=str(tmp_path / 'data'), backend='file')
    run = lambda cmd, **kw: types.SimpleNamespace(returncode=0, stdout='', stderr='')
    z = zipfile.ZipFile(io.BytesIO(P.support.bundle(cfg, {}, [], [], run=run, proc=str(proc), cgroup=str(own),
                                                    host_cgroup=str(host), container_id='9a59ab723977')))
    assert 'Z=3' in z.read('system/processes.txt').decode() and 'pids.max = 4915' in z.read('system/limits.txt').decode()
    z = zipfile.ZipFile(io.BytesIO(P.support.bundle(cfg, {}, [], [], run=run, proc=str(tmp_path / 'none'))))
    assert z.read('system/processes.txt').startswith(b'(not collected'), 'a diagnostic never breaks the bundle'


def test_proxy_image_runs_under_an_init_that_reaps_orphans():
    import pathlib
    df = (pathlib.Path(__file__).resolve().parents[1] / 'proxy' / 'Dockerfile').read_text()
    assert 'ENTRYPOINT ["/usr/bin/tini", "--"]' in df and ' tini ' in df and ' procps ' in df


def test_support_bundle_route_needs_the_token(tmp_path):
    cfg = P.config.Config(api_token='t0k', data_dir=str(tmp_path / 'data'), backend='file')
    app = P.api.create_app(cfg, types.SimpleNamespace(backend=P.images.FileBackend(), list=lambda: [], get=lambda i: None, jobs={}))
    c = app.test_client()
    assert c.get('/support/bundle').status_code == 401
    r = c.get('/support/bundle', headers={'Authorization': 'Bearer t0k'})
    assert r.status_code == 200 and r.mimetype == 'application/zip' and 'attachment; filename="hcm-proxy-' in r.headers['Content-Disposition']
    assert r.data[:2] == b'PK'
    assert P.identity.VERSION == '0.8.0'


def test_the_proxy_keeps_a_rotating_log_file(tmp_path):
    import importlib.util, logging
    try:
        import pythonjsonlogger  # noqa: F401
    except ImportError:          # not in the test requirements: a plain formatter stands in for the JSON one
        jl = types.ModuleType('pythonjsonlogger.jsonlogger')
        class JsonFormatter(logging.Formatter):
            def format(self, record):
                d = {'message': record.getMessage()}; self.add_fields(d, record, {}); return json.dumps(d)
            def add_fields(self, log_record, record, message_dict): pass
        jl.JsonFormatter = JsonFormatter
        pkg = types.ModuleType('pythonjsonlogger'); pkg.jsonlogger = jl
        sys.modules.setdefault('pythonjsonlogger', pkg); sys.modules.setdefault('pythonjsonlogger.jsonlogger', jl)
    spec = importlib.util.spec_from_file_location('proxy_log_under_test', os.path.join(_PROXY, 'log.py'))
    plog = importlib.util.module_from_spec(spec); spec.loader.exec_module(plog)
    root = logging.getLogger(); before = list(root.handlers), root.level
    try:
        plog.configure('INFO', str(tmp_path / 'logs'))
        logging.getLogger('proxy.mounts').warning('disk1-p1 not mounted: test')
        for h in root.handlers: h.flush()
        text = (tmp_path / 'logs' / 'proxy.log').read_text()
        assert 'disk1-p1 not mounted: test' in text and '"level": "WARNING"' in text
    finally:
        for h in root.handlers:
            if h not in before[0]: h.close()
        root.handlers[:] = before[0]; root.setLevel(before[1])


# ------------------------------------------------------------------ 0.5.6: image check after nbd disconnect
def test_disconnect_waits_until_the_nbd_server_has_closed_the_image(tmp_path, monkeypatch):
    """`qemu-nbd -d` returns before the server process has written its metadata and dropped the
    image lock; 0.5.4/0.5.5 ran qemu-img check in that window and ~2-3 % of backups failed."""
    proc = tmp_path / 'proc'
    _fake_proc(proc, [(1, 'tini', 'S', 0, 1, '/usr/bin/tini -- python proxy.py'),
                      (60, 'qemu-nbd', 'S', 1, 3, '/usr/bin/qemu-nbd -c /dev/nbd3 --cache=unsafe -f qcow2 a.qcow2'),
                      (61, 'qemu-nbd', 'S', 1, 3, 'qemu-nbd -c /dev/nbd4 -r b.qcow2'),
                      (62, 'qemu-nbd', 'Z', 1, 1, '')])
    be = P.images.NbdBackend(P.images.NbdPool(8, '/dev'))
    be.proc_dir = str(proc)
    assert be._server_pids('/dev/nbd3') == [60] and be._server_pids('/dev/nbd4') == [61]
    assert be._server_pids('/dev/nbd5') == [], 'a reaped or zombie server has closed its image'
    runs = []
    monkeypatch.setattr(P.images.subprocess, 'run', lambda cmd, **kw: runs.append(cmd) or types.SimpleNamespace(returncode=0, stdout='', stderr=''))
    monkeypatch.setattr(P.images, '_run', lambda cmd, timeout=3600: runs.append(cmd) or '')
    polls = []
    def sleep(s):
        polls.append(s)
        if len(polls) == 3:                                 # the server exits a little later
            (proc / '60' / 'cmdline').write_text('')
    monkeypatch.setattr(P.images.time, 'sleep', sleep)
    be._disconnect('/dev/nbd3', strict=True)
    assert ['qemu-nbd', '-d', '/dev/nbd3'] in runs and len(polls) == 3
    assert runs[-1] == ['sync'], 'the final sync runs after the server is gone'


def test_disconnect_gives_up_waiting_on_a_hung_server(tmp_path, monkeypatch):
    proc = tmp_path / 'proc'
    _fake_proc(proc, [(60, 'qemu-nbd', 'S', 1, 3, 'qemu-nbd -c /dev/nbd3 a.qcow2')])
    be = P.images.NbdBackend(P.images.NbdPool(8, '/dev'))
    be.proc_dir, be.server_exit_timeout = str(proc), 0.0
    monkeypatch.setattr(P.images.subprocess, 'run', lambda cmd, **kw: types.SimpleNamespace(returncode=0, stdout='', stderr=''))
    monkeypatch.setattr(P.images, '_run', lambda cmd, timeout=3600: '')
    be._disconnect('/dev/nbd3', strict=True)                # returns; the check then reports what it finds


def _check_backend(monkeypatch, answers):
    be = P.images.NbdBackend(P.images.NbdPool(1, '/dev'))
    be.check_lock_wait = 0
    calls = []
    def run(cmd, **kw):
        calls.append(cmd)
        rc, out, err = answers.pop(0)
        return types.SimpleNamespace(returncode=rc, stdout=out, stderr=err)
    monkeypatch.setattr(P.images.subprocess, 'run', run)
    return be, calls


def test_image_check_says_why_and_lets_leaks_pass(monkeypatch):
    be, calls = _check_backend(monkeypatch, [(0, 'No errors were found on the image.', '')])
    assert be.check_detail('/t/a.qcow2') is None and calls[0] == ['qemu-img', 'check', '/t/a.qcow2']
    be, _ = _check_backend(monkeypatch, [(3, 'Leaked cluster 17 refcount=1 reference=0\n2 leaked clusters were found on the image.\n'
                                             'This means waste of disk space, but no harm to data.', '')])
    assert be.check_detail('/t/a.qcow2') is None, 'leaked clusters waste space, the data is right'
    be, _ = _check_backend(monkeypatch, [(2, 'ERROR cluster 5 refcount=0 reference=1\n1 errors were found on the image.\n'
                                             'Data may be corrupted, or further writes to the image may corrupt it.', '')])
    d = be.check_detail('/t/a.qcow2')
    assert d.startswith('qemu-img check exit 2:') and '1 errors were found' in d and 'cluster 5' not in d, 'the summary, not the cluster list'
    be, _ = _check_backend(monkeypatch, [(2, '', 'boom')])
    assert not be.check('/t/x')
    be, _ = _check_backend(monkeypatch, [(2, 'ERROR cluster 5 refcount=0 reference=1\n\n1 errors were found on the image.\n'
                                             'Data may be corrupted, or further writes to the image may corrupt it.\n'
                                             '120/4096 = 2.93% allocated, 0.00% fragmented, 0.00% compressed clusters\n'
                                             'Image end offset: 126091264', '')])
    d = be.check_detail('/t/a.qcow2')
    assert '1 errors were found' in d and 'allocated' not in d and 'end offset' not in d, 'the verdict, not the statistics'


def test_image_check_retries_a_lock_and_then_reports_it(monkeypatch):
    lock = (1, '', 'qemu-img: Could not open \'/t/a.qcow2\': Failed to get shared "write" lock\nIs another process using the image [/t/a.qcow2]?')
    be, calls = _check_backend(monkeypatch, [lock, (0, '', '')])
    assert be.check_detail('/t/a.qcow2') is None and len(calls) == 2
    be, calls = _check_backend(monkeypatch, [lock] * 4)
    d = be.check_detail('/t/a.qcow2')
    assert len(calls) == 4 and 'exit 1' in d and 'lock' in d


def test_a_failed_image_check_names_the_reason_in_the_job_error(tmp_path):
    be = P.images.FileBackend()
    assert be.check_detail(str(tmp_path / 'missing')) == 'image missing' and not be.check(str(tmp_path / 'missing'))
    src = open(P.jobs.__file__).read()
    assert src.count("check_detail(") == 2 and "image check failed: {fname}: {problem}" in src


def test_proxy_vm_keeps_kernel_errors_off_its_console(tmp_path):
    """0.5.7: nbd error lines buried the login prompt on the proxy VM's console (seen on Lab 241)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location('proxy_hostcfg', os.path.join(os.path.dirname(__file__), '..', 'proxy', 'hostcfg.py'))
    hostcfg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hostcfg)
    f = tmp_path / 'printk'
    f.write_text('7\t4\t1\t7\n')
    assert hostcfg.quiet_kernel_console(str(f), tls='auto') == ('7 4 1 7', '3 4 1 7')
    assert f.read_text() == '3 4 1 7'
    f.write_text('7 4 1 7')
    assert hostcfg.quiet_kernel_console(str(f), tls='off') == (None, None), 'never inside the HCM stack (not our host)'
    assert f.read_text() == '7 4 1 7'
    f.write_text('2 4 1 7')
    assert hostcfg.quiet_kernel_console(str(f), tls='auto') == ('2 4 1 7', '2 4 1 7'), 'an already quieter console is left alone'


# ------------------------------------------------------------------ netcheck (test restores, T2)
def _netcheck():
    saved = sys.modules.pop('netcheck', None)
    sys.path.insert(0, _PROXY)
    try:
        return importlib.import_module('netcheck')
    finally:
        sys.path.remove(_PROXY)
        sys.modules.pop('netcheck', None)
        if saved:
            sys.modules['netcheck'] = saved


def _sysnet(tmp_path, ifaces):
    d = tmp_path / 'net'
    for name, mac in ifaces.items():
        (d / name).mkdir(parents=True)
        (d / name / 'address').write_text(mac + '\n')
    return str(d)


def test_netcheck_binds_everything_to_the_test_nic_and_cleans_up(tmp_path):
    nc = _netcheck()
    sysnet = _sysnet(tmp_path, {'lo': '00:00:00:00:00:00', 'ens3': '7c:4c:58:00:00:01', 'ens4': '7c:4c:58:00:00:99'})
    calls, probes = [], []
    res = nc.run('7C:4C:58:00:00:99', '172.16.0.250/25', [{'ip': '172.16.0.12', 'ports': [3389, 445]}], settle_s=0,
                 ping_fn=lambda ip, dev: probes.append(('ping', ip, dev)) or False,
                 tcp_fn=lambda ip, port, dev: probes.append(('tcp', ip, port, dev)) or port == 3389,
                 ip_fn=lambda *a: calls.append(a), sys_net=sysnet)
    assert res['interface'] == 'ens4' and res['results'] == {'172.16.0.12': {'ping': False, 'ports': {3389: True, 445: False}}}
    assert all(p[-1] == 'ens4' for p in probes), 'never through the management NIC (a restored VM keeps its production IP)'
    assert calls[:3] == [('link', 'set', 'ens4', 'up'), ('addr', 'replace', '172.16.0.250/25', 'dev', 'ens4', 'noprefixroute'),
                         ('route', 'replace', '172.16.0.12/32', 'dev', 'ens4', 'src', '172.16.0.250')]
    assert calls[-3:] == [('route', 'del', '172.16.0.12/32', 'dev', 'ens4'), ('addr', 'del', '172.16.0.250/25', 'dev', 'ens4'),
                          ('link', 'set', 'ens4', 'down')], 'the probe address and routes go again'


def test_netcheck_cleans_up_when_setting_the_probe_address_fails(tmp_path):
    """The link was brought up and the address added before the try: a failure there left the NIC up, and an
    interrupted check left the address, after which 'ip addr add' failed ("Address already assigned") until reboot."""
    nc = _netcheck()
    sysnet = _sysnet(tmp_path, {'ens4': '7c:4c:58:00:00:99'})
    calls = []

    def ip_fn(*a):
        calls.append(a)
        if a[0] == 'addr' and a[1] != 'del':
            raise nc.NetcheckError('ip addr: RTNETLINK answers: File exists')
    with pytest.raises(nc.NetcheckError):
        nc.run('7c:4c:58:00:00:99', '172.16.0.250/25', [{'ip': '172.16.0.12'}], settle_s=0, ip_fn=ip_fn, sys_net=sysnet,
               ping_fn=lambda ip, dev: True, tcp_fn=lambda ip, port, dev: True)
    assert calls[1][:2] == ('addr', 'replace')
    assert calls[-2:] == [('addr', 'del', '172.16.0.250/25', 'dev', 'ens4'), ('link', 'set', 'ens4', 'down')]


def test_netcheck_serves_dhcp_and_waits_until_the_vm_answers(tmp_path):
    nc = _netcheck()
    sysnet = _sysnet(tmp_path, {'ens4': '7c:4c:58:00:00:99'})
    answers = iter([False, False, True])
    servers = []

    class Srv:
        def __init__(self, cmd, **kw): self.cmd = cmd; self.stopped = False; servers.append(self)
        def terminate(self): self.stopped = True
        def wait(self, timeout=None): return 0
    t = [0.0]
    res = nc.run('7c:4c:58:00:00:99', '172.16.0.126/25', [{'ip': '172.16.0.52', 'ports': [22]}], settle_s=0,
                 ping_fn=lambda ip, dev: True, tcp_fn=lambda ip, port, dev: next(answers), ip_fn=lambda *a: None, sys_net=sysnet,
                 dhcp=[{'mac': '7C:4C:58:AA:BB:CC', 'ip': '172.16.0.52'}], wait_s=600, interval_s=10, popen=Srv,
                 sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0])
    assert res['answered'] and res['after_s'] == 20 and res['results']['172.16.0.52']['ports'] == {22: True}
    cmd = servers[0].cmd
    assert '--dhcp-host=7c:4c:58:aa:bb:cc,172.16.0.52,infinite' in cmd and '--dhcp-range=172.16.0.0,static,255.255.255.128,1h' in cmd
    assert '--interface=ens4' in cmd and '--port=0' in cmd and '--dhcp-option=3' in cmd, 'only the test NIC, no DNS, no router'
    assert servers[0].stopped, 'the DHCP server stops with the check'
    t[0] = 0.0
    res = nc.run('7c:4c:58:00:00:99', '172.16.0.126/25', [{'ip': '172.16.0.52', 'ports': [22]}], settle_s=0,
                 ping_fn=lambda ip, dev: True, tcp_fn=lambda ip, port, dev: False, ip_fn=lambda *a: None, sys_net=sysnet,
                 wait_s=30, interval_s=10, sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0])
    assert not res['answered'] and res['after_s'] == 30


def test_netcheck_refuses_without_the_nic_or_with_a_bad_probe(tmp_path):
    nc = _netcheck()
    sysnet = _sysnet(tmp_path, {'eth0': '02:42:ac:11:00:02'})        # bridge network: only the container's veth
    with pytest.raises(nc.NetcheckError, match='host networking'):
        nc.run('7c:4c:58:00:00:99', '172.16.0.250/25', [], ip_fn=lambda *a: None, sys_net=sysnet)
    with pytest.raises(nc.NetcheckError, match='prefix'):
        nc.parse_probe('172.16.0.250/32')
    with pytest.raises(nc.NetcheckError):
        nc.parse_probe('not-an-ip')


def test_host_network_is_detected_from_the_host_interfaces(tmp_path):
    nc = _netcheck()
    host = _sysnet(tmp_path / 'h', {'ens3': 'aa', 'docker0': 'bb', 'lo': 'cc'})
    assert nc.host_network(_sysnet(tmp_path / 'c1', {'ens3': 'aa', 'lo': 'cc'}), host) is True
    assert nc.host_network(_sysnet(tmp_path / 'c2', {'eth0': 'dd', 'lo': 'cc'}), host) is False


def test_a_netcheck_job_needs_no_backup_target(tmp_path):
    """Live 2026-11-21: the API demanded target.uri for every job kind; netcheck has none."""
    cfg = P.config.Config(api_token='t0k', data_dir=str(tmp_path / 'data'), backend='file')
    submitted = []
    engine = types.SimpleNamespace(backend=P.images.FileBackend(), list=lambda: [], get=lambda i: None, jobs={},
                                   submit=lambda kind, req: submitted.append(kind) or types.SimpleNamespace(id='j1', state='queued'))
    c = P.api.create_app(cfg, engine).test_client()
    h = {'Authorization': 'Bearer t0k'}
    r = c.post('/jobs/netcheck', json={'mac': 'aa', 'probe': '10.0.0.9/24', 'targets': []}, headers=h)
    assert r.status_code in (200, 201, 202) and submitted == ['netcheck']
    assert c.post('/jobs/verify', json={'chain_dir': 'x', 'target': {}}, headers=h).status_code == 400


# ----------------------------------------------------------------------------- vulnerability scan: inventory
DPKG = """Package: libarchive13t64
Status: install ok installed
Architecture: amd64
Source: libarchive
Version: 3.7.2-2ubuntu0.9
Description: multi-format archive
 continuation line: Version: 9.9

Package: linux-image-6.8.0-149-generic
Status: install ok installed
Source: linux-signed
Version: 6.8.0-149.149
Architecture: amd64

Package: linux-image-6.8.0-100-generic
Status: deinstall ok config-files
Version: 6.8.0-100.100

Package: libssl3t64
Status: install ok installed
Source: openssl (3.0.13-0ubuntu3.4)
Version: 3.0.13-0ubuntu3.4
Architecture: amd64
"""


def test_dpkg_status_keeps_installed_packages_with_their_source_package():
    pk = P.inventory.parse_dpkg_status(DPKG)
    assert [p['name'] for p in pk] == ['libarchive13t64', 'linux-image-6.8.0-149-generic', 'libssl3t64'], 'config-files leftovers are not installed'
    assert pk[0] == {'name': 'libarchive13t64', 'version': '3.7.2-2ubuntu0.9', 'arch': 'amd64', 'source': 'libarchive', 'source_version': '3.7.2-2ubuntu0.9'}
    assert (pk[2]['source'], pk[2]['source_version']) == ('openssl', '3.0.13-0ubuntu3.4')


def test_apk_installed_and_os_release():
    apk = 'C:Q1abc=\nP:musl\nV:1.2.5-r0\nA:x86_64\no:musl\n\nP:busybox\nV:1.36.1-r29\nA:x86_64\no:busybox\n'
    assert [(p['name'], p['version'], p['source']) for p in P.inventory.parse_apk_installed(apk)] == [('musl', '1.2.5-r0', 'musl'), ('busybox', '1.36.1-r29', 'busybox')]
    osr = P.inventory.parse_os_release('NAME="Ubuntu"\nVERSION_ID="24.04"\nID=ubuntu\nID_LIKE=debian\nPRETTY_NAME="Ubuntu 24.04.1 LTS"\nVERSION_CODENAME=noble\n# x\n')
    assert osr['ID'] == 'ubuntu' and osr['VERSION_ID'] == '24.04' and osr['VERSION_CODENAME'] == 'noble' and osr['PRETTY_NAME'] == 'Ubuntu 24.04.1 LTS'


def _rpm_header(tags: dict) -> bytes:
    """A header as rpm stores it in rpmdb.sqlite (big-endian index + data store)."""
    import struct
    index, store = b'', b''
    for tag, val in tags.items():
        if isinstance(val, int):
            while len(store) % 4:
                store += b'\0'
            index += struct.pack('>IIiI', tag, 4, len(store), 1); store += struct.pack('>I', val)
        else:
            index += struct.pack('>IIiI', tag, 6, len(store), 1); store += val.encode() + b'\0'
    return struct.pack('>II', len(tags), len(store)) + index + store


def test_rpm_sqlite_database_is_read_without_rpm(tmp_path):
    import sqlite3
    db = tmp_path / 'rpmdb.sqlite'
    con = sqlite3.connect(db); con.execute('CREATE TABLE Packages (hnum INTEGER PRIMARY KEY, blob BLOB)')
    con.execute('INSERT INTO Packages (blob) VALUES (?)', (_rpm_header({1000: 'openssh', 1001: '8.7p1', 1002: '38.el9_4.1', 1022: 'x86_64', 1044: 'openssh-8.7p1-38.el9_4.1.src.rpm'}),))
    con.execute('INSERT INTO Packages (blob) VALUES (?)', (_rpm_header({1000: 'shadow-utils', 1001: '4.9', 1002: '9.el9', 1003: 2, 1022: 'x86_64', 1044: 'shadow-utils-4.9-9.el9.src.rpm'}),))
    con.execute('INSERT INTO Packages (blob) VALUES (?)', (_rpm_header({1000: 'gpg-pubkey', 1001: 'abc', 1002: '1'}),))
    con.commit(); con.close()
    os.chmod(db, 0o444)                                    # read-only like the guest's filesystem: no journal may be created
    pk = P.inventory.parse_rpmdb_sqlite(str(db))
    assert pk == [{'name': 'openssh', 'version': '0:8.7p1-38.el9_4.1', 'arch': 'x86_64', 'source': 'openssh', 'source_version': '0:8.7p1-38.el9_4.1'},
                  {'name': 'shadow-utils', 'version': '2:4.9-9.el9', 'arch': 'x86_64', 'source': 'shadow-utils', 'source_version': '2:4.9-9.el9'}]
    assert sorted(os.listdir(tmp_path)) == ['rpmdb.sqlite']
    with pytest.raises(ValueError):
        P.inventory.parse_rpm_header(b'\xff\xff\xff\xff\0\0\0\0')


def _guest(tmp_path, name='g'):
    root = tmp_path / name
    (root / 'usr' / 'lib').mkdir(parents=True); (root / 'etc').mkdir(); (root / 'var' / 'lib' / 'dpkg').mkdir(parents=True)
    (root / 'usr' / 'lib' / 'os-release').write_text('ID=ubuntu\nVERSION_ID="24.04"\nVERSION_CODENAME=noble\n')
    os.symlink('../usr/lib/os-release', root / 'etc' / 'os-release')
    (root / 'var' / 'lib' / 'dpkg' / 'status').write_text(DPKG)
    return root


def test_linux_inventory_kernels_services_firewall_and_notes(tmp_path):
    root = _guest(tmp_path)
    sd = root / 'etc' / 'systemd' / 'system'; (sd / 'multi-user.target.wants').mkdir(parents=True)
    os.symlink('/lib/systemd/system/ssh.service', sd / 'multi-user.target.wants' / 'ssh.service')
    os.symlink('/dev/null', sd / 'cups-browsed.service')
    (root / 'etc' / 'nftables.conf').write_text('table inet filter { chain input { tcp dport 631 drop } }\n')
    inv = P.inventory.collect([{'name': 'disk1-p2', 'fstype': 'ext4', 'mountpoint': str(root)}], str(tmp_path))
    assert inv['notes'] == []
    s = inv['systems'][0]
    assert s['kind'] == 'linux' and s['os']['VERSION_CODENAME'] == 'noble' and s['package_manager'] == 'dpkg' and s['package_count'] == 3
    assert s['kernels'] == ['6.8.0-149-generic'], 'only installed kernel images'
    assert s['services'] == {'enabled': ['ssh.service'], 'masked': ['cups-browsed.service']}
    assert s['firewall'][0]['path'] == '/etc/nftables.conf' and 'dport 631 drop' in s['firewall'][0]['text']
    assert s['filesystem'] == 'disk1-p2'
    assert not [d for d in os.listdir(tmp_path) if d.startswith('inventory-')], 'scratch directory removed'


def test_guest_links_never_lead_the_inventory_out_of_the_guest(tmp_path):
    """os-release or the package database pointing at the proxy's own files must read nothing of the proxy."""
    secret = tmp_path / 'proxy-own'; secret.mkdir()
    (secret / 'os-release').write_text('ID=proxy\n'); (secret / 'status').write_text(DPKG)
    root = tmp_path / 'evil'; (root / 'etc').mkdir(parents=True); (root / 'var' / 'lib' / 'dpkg').mkdir(parents=True)
    os.symlink(str(secret / 'os-release'), root / 'etc' / 'os-release')
    os.symlink(str(secret / 'status'), root / 'var' / 'lib' / 'dpkg' / 'status')
    inv = P.inventory.collect([{'name': 'd', 'fstype': 'ext4', 'mountpoint': str(root)}], str(tmp_path))
    assert inv['systems'] == [] and inv['notes'] == ['no operating system found on any filesystem']


def test_unsupported_or_missing_package_databases_are_named(tmp_path):
    root = _guest(tmp_path, 'el8'); os.remove(root / 'var' / 'lib' / 'dpkg' / 'status')
    (root / 'var' / 'lib' / 'rpm').mkdir(parents=True); (root / 'var' / 'lib' / 'rpm' / 'Packages').write_bytes(b'\0' * 64)
    inv = P.inventory.collect([{'name': 'r', 'fstype': 'xfs', 'mountpoint': str(root)}], str(tmp_path))
    assert inv['systems'][0]['package_manager'] == 'rpm' and inv['systems'][0]['packages'] == []
    assert 'Berkeley DB' in inv['notes'][0]
    os.remove(root / 'var' / 'lib' / 'rpm' / 'Packages')
    inv = P.inventory.collect([{'name': 'r', 'fstype': 'xfs', 'mountpoint': str(root)}], str(tmp_path))
    assert inv['notes'] == ['no package database found (dpkg, rpm or apk)']


class _FakeHive:
    """{key path: {value name: value}}; subkeys derived from the paths."""
    def __init__(self, keys):
        self.keys = keys
    def values(self, path):
        return dict(self.keys[path]) if path in self.keys else None
    def subkeys(self, path):
        pre = path.rstrip('\\') + '\\'
        names = sorted({k[len(pre):].split('\\')[0] for k in self.keys if k.startswith(pre)})
        return [(n, dict(self.keys.get(pre + n, {}))) for n in names]


def _windows(tmp_path):
    root = tmp_path / 'win'
    cfg = root / 'WINDOWS' / 'system32' / 'Config'; cfg.mkdir(parents=True)         # case differs from the code's paths on purpose
    (cfg / 'SOFTWARE').write_bytes(b'regf'); (cfg / 'system').write_bytes(b'regf')
    for u in ('anna', 'Default'):
        (root / 'Users' / u).mkdir(parents=True); (root / 'Users' / u / 'NTUSER.DAT').write_bytes(b'regf')
    U = r'\Microsoft\Windows\CurrentVersion\Uninstall'
    software = _FakeHive({
        r'\Microsoft\Windows NT\CurrentVersion': {'ProductName': 'Windows Server 2016 Datacenter', 'EditionID': 'ServerDatacenter', 'CurrentBuild': '14393', 'UBR': 9140},
        U + r'\{AAAA0000-1111-2222-3333-444455556666}': {'DisplayName': 'PuTTY release 0.74 (64-bit)', 'DisplayVersion': '0.74.0.0', 'Publisher': 'Simon Tatham', 'WindowsInstaller': 1},
        U + r'\KB5005573': {'DisplayName': 'Update', 'ParentKeyName': 'Windows'},
        U + r'\Hidden': {'DisplayName': 'component', 'SystemComponent': 1},
        r'\WOW6432Node' + U + r'\Google Chrome': {'DisplayName': 'Google Chrome', 'DisplayVersion': '159.0.8154.59', 'Publisher': 'Google LLC'},
        r'\Classes\Installer\UpgradeCodes\168AAE9C27B2FAF4F9EEEE1BDAF51DE5': {'0000AAAA11112222333344445555666' + '6': ''},
        r'\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired': {'x': 1},
        r'\Microsoft\Office\ClickToRun\Configuration': {'VersionToReport': '16.0.19127.20000', 'Platform': 'x64'},
        r'\Microsoft\NET Framework Setup\NDP\v4\Full': {'Release': 528049, 'Version': '4.8.03761'},
        r'\Policies\Microsoft\WindowsFirewall\FirewallRules': {'gpo1': 'v2.30|Action=Block|Dir=In|LPort=445|'},
    })
    system = _FakeHive({
        r'\Select': {'Current': 2},
        r'\ControlSet002\Control\Session Manager': {'PendingFileRenameOperations': ''},
        r'\ControlSet002\Services\Spooler': {'Start': 4, 'Type': 16},
        r'\ControlSet002\Services\NoStart': {'Type': 1},
        r'\ControlSet002\Services\SharedAccess\Parameters\FirewallPolicy\FirewallRules': {'r1': 'v2.30|Action=Allow|Dir=In|LPort=3389|'},
    })
    user = _FakeHive({r'\Software' + U + r'\OneDriveSetup.exe': {'DisplayName': 'Microsoft OneDrive', 'DisplayVersion': '20.169.0823.0006'}})
    opened = []

    def open_hive(path, scratch, notes, label, replay=True):
        opened.append((label, replay))
        name = os.path.basename(path).upper()
        if name == 'NTUSER.DAT':
            if 'Default' in path:
                raise OSError('damaged')
            return user
        return software if name == 'SOFTWARE' else system
    return root, open_hive, opened


def test_windows_inventory_from_the_hives(tmp_path):
    root, open_hive, opened = _windows(tmp_path)
    inv = P.inventory.collect([{'name': 'disk1-p2', 'fstype': 'ntfs', 'mountpoint': str(root)}], str(tmp_path), open_hive=open_hive)
    s = inv['systems'][0]
    assert s['kind'] == 'windows' and s['os']['ProductName'] == 'Windows Server 2016 Datacenter' and (s['os']['CurrentBuild'], s['os']['UBR']) == ('14393', 9140)
    assert s['pending_reboot'] == {'windows_update': True, 'component_servicing': False, 'file_rename': False}, 'empty rename list = nothing pending'
    apps = {a['name']: a for a in s['apps']}
    assert set(apps) == {'PuTTY release 0.74 (64-bit)', 'Google Chrome', 'Microsoft OneDrive'}, 'updates and system components left out'
    assert apps['PuTTY release 0.74 (64-bit)']['upgrade_code'] == '{C9EAA861-2B72-4FAF-9FEE-EEB1AD5FD15E}' and apps['PuTTY release 0.74 (64-bit)']['msi']
    assert apps['Google Chrome']['scope'] == 'machine-32' and apps['Microsoft OneDrive'] == {
        'scope': 'user', 'key': 'OneDriveSetup.exe', 'name': 'Microsoft OneDrive', 'version': '20.169.0823.0006', 'publisher': None, 'msi': False, 'profile': 'anna'}
    assert s['profiles_read'] == 1 and inv['notes'] == ['profile Default: NTUSER.DAT not readable (OSError)'], 'one broken profile is a note'
    assert s['services'] == [{'name': 'Spooler', 'start': 4, 'type': 16}], 'the current control set, services with a start type'
    assert {(r['source'], r['id']) for r in s['firewall']} == {('local', 'r1'), ('gpo', 'gpo1')}
    assert s['products']['office_c2r']['VersionToReport'] == '16.0.19127.20000' and s['products']['dotnet_framework']['release'] == 528049
    assert s['products']['dotnet_framework']['v35'] is False and 'dotnet_files' not in s['products'], 'no runtime files on this disk'
    assert opened[:2] == [('SOFTWARE', True), ('SYSTEM', True)] and all(not r for l, r in opened[2:]), 'profiles are read without log replay'


def _pe(version, junk=b''):
    """A minimal PE file: DOS header, PE header, one .rsrc section holding a VS_FIXEDFILEINFO."""
    import struct
    a, b, c, d = version
    rsrc = junk + b'\xbd\x04\xef\xfe' + struct.pack('<III', 0x10000, (a << 16) | b, (c << 16) | d) + b'\0' * 40
    dos = b'MZ' + b'\0' * 58 + struct.pack('<I', 64)
    coff = b'PE\0\0' + struct.pack('<HHIIIHH', 0x8664, 1, 0, 0, 0, 0, 0)
    ptr = 64 + len(coff) + 40
    section = b'.rsrc\0\0\0' + struct.pack('<IIII', len(rsrc), 0x1000, len(rsrc), ptr) + b'\0' * 16
    return dos + coff + section + rsrc


def test_dotnet_runtimes_are_read_from_their_files(tmp_path):
    v4 = tmp_path / 'Windows' / 'Microsoft.NET' / 'Framework64' / 'v4.0.30319'
    v2 = tmp_path / 'Windows' / 'Microsoft.NET' / 'framework' / 'V2.0.50727'     # case differs: NTFS ignores it
    v4.mkdir(parents=True), v2.mkdir(parents=True)
    (v4 / 'mscorlib.dll').write_bytes(_pe((4, 7, 4152, 0)))
    (v4 / 'System.Web.dll').write_bytes(_pe((4, 7, 4101, 0), junk=b'\xbd\x04\xef\xfe' + b'\x01' * 8))  # a stray signature first
    (v4 / 'msvcr120_clr0400.dll').write_bytes(_pe((12, 0, 52519, 0)))     # a C runtime in the same directory
    (v4 / 'notes.txt').write_bytes(_pe((4, 9, 9999, 0)))
    (v4 / 'broken.dll').write_bytes(b'MZ' + b'\0' * 10)
    (v4 / 'link.dll').symlink_to('/etc/hosts')
    (v2 / 'mscorwks.dll').write_bytes(_pe((2, 0, 50727, 8990)))
    assert P.inventory.pe_file_version(str(v4 / 'mscorlib.dll')) == (4, 7, 4152, 0)
    assert P.inventory.pe_file_version(str(v4 / 'broken.dll')) is None
    out = P.inventory.dotnet_files(str(tmp_path))
    assert out == {'v4': '4.7.4152.0', 'v4_files': 4, 'v2': '2.0.50727.8990', 'v2_files': 1}, \
        'the newest 4.x version among the DLLs; other files, other majors and links left out'
    assert P.inventory.dotnet_files(str(tmp_path / 'nothing')) == {}


def test_guid_unpacking_and_a_filesystem_that_fails_is_a_note(tmp_path):
    assert P.inventory.unpack_guid('168AAE9C27B2FAF4F9EEEE1BDAF51DE5') == '{C9EAA861-2B72-4FAF-9FEE-EEB1AD5FD15E}'
    assert P.inventory.unpack_guid('nope') is None
    root, _, _ = _windows(tmp_path)
    def broken(*a):
        raise RuntimeError('bad hive')
    inv = P.inventory.collect([{'name': 'disk1-p2', 'fstype': 'ntfs', 'mountpoint': str(root)}], str(tmp_path), open_hive=broken)
    assert inv['systems'] == [] and inv['notes'][0] == 'disk1-p2: inventory failed (RuntimeError: bad hive)'


def test_inventory_route_on_a_mount(flr, tmp_path):
    app = P.api.create_app(flr.cfg, types.SimpleNamespace(backend=P.images.FileBackend(), list=lambda: [], get=lambda i: None, jobs={}), flr.mm)
    c = app.test_client(); H = {'Authorization': 'Bearer t0k'}
    u = 'ffff6666-0000-0000-0000-000000000000'; _clone_device(flr, u)
    mid = c.post('/mounts', json={'devices': [u]}, headers=H).get_json()['id']
    fs = flr.mm.mounts[mid].filesystems[1]['mountpoint']
    g = _guest(tmp_path)
    for rel in ('usr/lib/os-release', 'var/lib/dpkg/status'):
        os.makedirs(os.path.dirname(os.path.join(fs, rel)), exist_ok=True); shutil.copy(g / rel, os.path.join(fs, rel))
    os.symlink('../usr/lib/os-release', os.path.join(fs, 'etc', 'os-release'))
    r = c.get(f'/mounts/{mid}/inventory', headers=H)
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert [s['filesystem'] for s in body['systems']] == ['disk1-p2'] and body['systems'][0]['package_count'] == 3
    assert c.get('/mounts/nope/inventory', headers=H).status_code == 404
    assert c.get(f'/mounts/{mid}/inventory').status_code == 401
    assert c.get(f'/mounts/{mid}/inventory?seconds=soon', headers=H).status_code == 400
    seen = []
    real = P.inventory.collect
    P.api.inventory.collect = lambda fss, base, seconds=0: seen.append(seconds) or real(fss, base)
    try:
        for asked in ('120', '1', '99999'):
            assert c.get(f'/mounts/{mid}/inventory?seconds={asked}', headers=H).status_code == 200
    finally:
        P.api.inventory.collect = real
    assert seen == [120, 10, P.inventory.WINDOWS_SECONDS], 'the caller\'s time limit reaches the parser, within bounds'


def test_windows_parsing_runs_in_a_limited_child_process(tmp_path):
    """A guest's registry is untrusted input: a hive that blows up the parser costs that scan, not the proxy."""
    notes = []
    assert P.inventory.windows_isolated(str(tmp_path), str(tmp_path), notes) is None and notes == [], 'no hives: not Windows, no note'
    cfg = tmp_path / 'Windows' / 'System32' / 'config'
    cfg.mkdir(parents=True)
    for h in ('SOFTWARE', 'SYSTEM'):
        cfg.joinpath(h).write_bytes(_regf({}))
    notes = []
    assert P.inventory.windows_isolated(str(tmp_path), str(tmp_path), notes, memory=1 << 20) is None
    assert notes and notes[0].startswith('Windows registry not read'), notes
    notes = []
    assert P.inventory.windows_isolated(str(tmp_path), str(tmp_path), notes, seconds=0) is None
    assert notes == ['Windows registry not read: parsing took longer than 0 minutes']


# ----------------------------------------------------------------------------- regf (registry hives)
def _regf(tree: dict, minor: int = 5, mutate=None) -> bytes:
    """A minimal hive file: {key: {'values': {name: (type, bytes)}, 'keys': {...}}} under an unnamed root.
    Cells go into one hive bin; mutate(cells) may change a cell's bytes after layout to forge damage."""
    import struct as st
    cells = []                                                   # [offset, bytes]
    end = 0x20                                                   # after the hbin header

    def cell(payload: bytes) -> int:
        nonlocal end
        size = (len(payload) + 4 + 7) & ~7
        off = end
        cells.append([off, bytearray(st.pack('<i', -size) + payload + b'\0' * (size - 4 - len(payload)))])
        end += size
        return off

    def value(name: str, vtype: int, data: bytes) -> int:
        nm = name.encode('latin-1')
        if len(data) <= 4:
            dsize, doff = len(data) | 0x80000000, st.unpack('<I', data.ljust(4, b'\0'))[0]
        else:
            dsize, doff = len(data), cell(data)
        return cell(b'vk' + st.pack('<HIIIHH', len(nm), dsize, doff, vtype, 1, 0) + nm)

    def key(name: str, node: dict) -> int:
        me = cell(bytes(0x4C + len(name)))                       # placed first: the root sits at a fixed offset
        subs = [key(k, v) for k, v in node.get('keys', {}).items()]
        vals = [value(k, *v) for k, v in node.get('values', {}).items()]
        sublist = cell(b'lf' + st.pack('<H', len(subs)) + b''.join(st.pack('<I4s', o, b'\0' * 4) for o in subs)) if subs else 0xFFFFFFFF
        vallist = cell(b''.join(st.pack('<I', o) for o in vals)) if vals else 0xFFFFFFFF
        nm = name.encode('latin-1')
        body = bytearray(0x4C)
        body[0:2] = b'nk'
        st.pack_into('<H', body, 2, 0x20)                        # compressed (latin-1) name
        st.pack_into('<I', body, 0x14, len(subs))
        st.pack_into('<I', body, 0x1C, sublist)
        st.pack_into('<I', body, 0x24, len(vals))
        st.pack_into('<I', body, 0x28, vallist)
        st.pack_into('<H', body, 0x48, len(nm))
        slot = next(c for c in cells if c[0] == me)
        slot[1][4:4 + len(body) + len(nm)] = bytes(body) + nm
        return me

    root = key('ROOT', tree)
    if mutate:
        mutate(cells)
        end = max(o + len(r) for o, r in cells)
    size = (end + 4095) & ~4095
    hbin = bytearray(size)
    hbin[0:4] = b'hbin'
    st.pack_into('<I', hbin, 8, size)
    for off, raw in cells:
        hbin[off:off + len(raw)] = raw
    base = bytearray(4096)
    base[0:4] = b'regf'
    st.pack_into('<II', base, 4, 1, 1)                           # cleanly closed
    st.pack_into('<IIII', base, 0x14, 1, minor, 0, 1)
    st.pack_into('<II', base, 0x24, root, size)
    st.pack_into('<I', base, 508, P.regf.base_checksum(base))
    return bytes(base) + bytes(hbin)


def _sz(s: str) -> tuple:
    return 1, (s + '\0').encode('utf-16-le')


def test_regf_reads_keys_values_and_types(tmp_path):
    import struct as st
    hive = _regf({'keys': {'Microsoft': {'keys': {'Windows NT': {'keys': {'CurrentVersion': {'values': {
        'ProductName': _sz('Windows Server 2016 Datacenter'),
        'CurrentBuildNumber': _sz('14393'),
        'UBR': (4, st.pack('<I', 9140)),
        'InstallTime': (11, st.pack('<Q', 1 << 40)),
        'PendingFileRenameOperations': (7, '\\??\\C:\\a\0\0\\??\\C:\\b\0\0'.encode('utf-16-le')),
        'Path/With/Slash': _sz('x'),
        '': _sz('default'),
        'Blob': (3, b'\x01\x02\x03'),
    }}}}}}, 'Software/Odd': {'values': {'v': _sz('slash in a key name')}}}})
    p = tmp_path / 'SOFTWARE'
    p.write_bytes(hive)
    h = P.regf.Hive.open(str(p))
    v = h.values(r'\microsoft\WINDOWS NT\CurrentVersion')        # case-insensitive, like Windows
    assert v['ProductName'] == 'Windows Server 2016 Datacenter' and v['CurrentBuildNumber'] == '14393'
    assert v['UBR'] == 9140 and v['InstallTime'] == 1 << 40
    assert v['PendingFileRenameOperations'] == ['\\??\\C:\\a', '\\??\\C:\\b']
    assert v['Path/With/Slash'] == 'x' and v['(default)'] == 'default' and v['Blob'] == '010203'
    assert h.values(r'\Software/Odd') == {'v': 'slash in a key name'}, "'/' is part of a key name, not a separator"
    assert h.values(r'\Microsoft\Nope') is None and h.subkeys(r'\Nope') == []
    assert [n for n, _ in h.subkeys('\\')] == ['Microsoft', 'Software/Odd']
    assert [n for n, _ in h.subkeys(r'\Microsoft\Windows NT')] == ['CurrentVersion']


def test_regf_big_data_values(tmp_path):
    """Values over 16344 bytes live in 'db' segment cells (hive format 1.4 and later)."""
    import struct as st
    text = ''.join(chr(0x41 + i % 26) for i in range(12000))     # 24000 bytes in UTF-16
    data = (text + '\0').encode('utf-16-le')
    seg1, seg2 = data[:16344], data[16344:]
    marker = 'BIGDATA'

    def mutate(cells):
        # swap the plain data cell of the value 'Big' for a db cell + segment list + two segments
        big = next(c for c in cells if len(c[1]) - 4 >= len(data) and c[1][4:4 + len(data)] == data)
        off = big[0]
        end = max(o + len(r) for o, r in cells)
        def put(payload):
            nonlocal end
            size = (len(payload) + 4 + 7) & ~7
            o = end
            cells.append([o, st.pack('<i', -size) + payload + b'\0' * (size - 4 - len(payload))])
            end += size
            return o
        s1, s2 = put(seg1), put(seg2)
        lst = put(st.pack('<II', s1, s2))
        db = b'db' + st.pack('<HI', 2, lst)
        big[1] = st.pack('<i', -16) + db + b'\0' * (12 - len(db))
        cells[:] = [c for c in cells if c is not big] + [[off, big[1]]]
    p = tmp_path / 'h'
    p.write_bytes(_regf({'keys': {'K': {'values': {'Big': (1, data), 'Mark': _sz(marker)}}}}, mutate=mutate))
    v = P.regf.Hive.open(str(p)).values(r'\K')
    assert v['Big'] == text and v['Mark'] == marker


def test_regf_damage_stays_local(tmp_path):
    """The hive comes from a guest: bad offsets, wrong signatures and list loops raise RegfError or skip
    one value, never read outside the file or loop forever."""
    import struct as st
    with pytest.raises(P.regf.RegfError):
        P.regf.Hive(b'nope' + b'\0' * 5000)
    short = tmp_path / 'short'
    short.write_bytes(b'regf')
    with pytest.raises(P.regf.RegfError):
        P.regf.Hive.open(str(short))

    def bad_value(cells):                                        # value 'Bad' points its data far outside the hive
        for c in cells:
            if c[1][4:6] == b'vk' and c[1][4 + 0x14:4 + 0x17] == b'Bad':
                st.pack_into('<I', c[1], 4 + 4, 64)              # size 64: not inline
                st.pack_into('<I', c[1], 4 + 8, 0x7FFFFFF0)
    p = tmp_path / 'v'
    p.write_bytes(_regf({'keys': {'K': {'values': {'Bad': _sz('long enough to need a cell'), 'Good': _sz('ok')}}}}, mutate=bad_value))
    assert P.regf.Hive.open(str(p)).values(r'\K') == {'Good': 'ok'}, 'one damaged value is skipped, the rest read'

    def fan_out(cells):                                          # root list -> ri x50 -> the same ri x50 ... -> the real lf:
        lf = next(c for c in cells if c[1][4:6] == b'lf')        # no loop, yet 50**depth reads without the repeat guard
        end = max(o + len(r) for o, r in cells)
        prev = lf[0]
        for _ in range(4):
            cells.append([end, bytearray(st.pack('<i', -216) + b'ri' + st.pack('<H', 50) + st.pack('<I', prev) * 50 + b'\0' * 8)])
            prev, end = end, end + 216
        for c in cells:
            if c[1][4:6] == b'nk' and c[1][4 + 0x4C:4 + 0x50] == b'ROOT':
                st.pack_into('<I', c[1], 4 + 0x1C, prev)
    def stray(cells):                                            # the root's list names a value cell as its second key
        lf = next(c for c in cells if c[1][4:6] == b'lf')
        vk = next(c for c in cells if c[1][4:6] == b'vk')
        st.pack_into('<I', lf[1], 4 + 4 + 8, vk[0])
    p = tmp_path / 'stray'
    p.write_bytes(_regf({'keys': {'A': {'values': {'x': _sz('1')}}, 'B': {}, 'C': {}}}, mutate=stray))
    h = P.regf.Hive.open(str(p))
    assert [n for n, _ in h.subkeys('\\')] == ['A', 'C'] and len(h.skipped) == 1, 'the damaged key is skipped and counted'
    p = tmp_path / 'fan'
    p.write_bytes(_regf({'keys': {'A': {}}}, mutate=fan_out))
    with pytest.raises(P.regf.RegfError):
        P.regf.Hive.open(str(p)).subkeys('\\')


def test_inventory_reads_real_hive_files(tmp_path):
    """End to end on hive files (no stand-in): the child process reads SOFTWARE / SYSTEM / NTUSER.DAT with regf."""
    import struct as st
    cfg = tmp_path / 'Windows' / 'System32' / 'config'
    cfg.mkdir(parents=True)
    cfg.joinpath('SOFTWARE').write_bytes(_regf({'keys': {'Microsoft': {'keys': {
        'Windows NT': {'keys': {'CurrentVersion': {'values': {'ProductName': _sz('Windows Server 2016 Standard'),
                                                               'CurrentBuild': _sz('14393'), 'UBR': (4, st.pack('<I', 6529))}}}},
        'Windows': {'keys': {'CurrentVersion': {'keys': {'Uninstall': {'keys': {
            'PuTTY': {'values': {'DisplayName': _sz('PuTTY release 0.74'), 'DisplayVersion': _sz('0.74')}}}}}}}}}}}}))
    cfg.joinpath('SYSTEM').write_bytes(_regf({'keys': {'Select': {'values': {'Current': (4, st.pack('<I', 1))}},
                                                       'ControlSet001': {'keys': {'Services': {'keys': {
                                                           'Spooler': {'values': {'Start': (4, st.pack('<I', 4)), 'Type': (4, st.pack('<I', 16))}}}}}}}}))
    prof = tmp_path / 'Users' / 'alice'
    prof.mkdir(parents=True)
    prof.joinpath('NTUSER.DAT').write_bytes(_regf({'keys': {'Software': {'keys': {'Microsoft': {'keys': {'Windows': {'keys': {
        'CurrentVersion': {'keys': {'Uninstall': {'keys': {'OneDriveSetup.exe': {'values': {
            'DisplayName': _sz('Microsoft OneDrive'), 'DisplayVersion': _sz('23.1')}}}}}}}}}}}}}}))
    notes = []
    s = P.inventory.windows_isolated(str(tmp_path), str(tmp_path / 'scratch'), notes)
    assert notes == [], notes
    assert s['os']['ProductName'] == 'Windows Server 2016 Standard' and s['os']['UBR'] == 6529, s['os']
    apps = {a['name']: a for a in s['apps']}
    assert apps['PuTTY release 0.74']['version'] == '0.74'
    assert apps['Microsoft OneDrive']['profile'] == 'alice' and s['profiles_read'] == 1
    assert {'name': 'Spooler', 'start': 4, 'type': 16} in s['services']


# ----------------------------------------------------------------------------- regf transaction log replay
def _dirty(clean: bytes, seq: int = 100) -> bytes:
    """`clean` with its base block marked as an interrupted write (primary = secondary + 1)."""
    import struct as st
    b = bytearray(clean)
    st.pack_into('<II', b, 4, seq + 1, seq)
    st.pack_into('<I', b, 508, P.regf.base_checksum(b))
    return bytes(b)


def _hvle(seq: int, hbins: int, pages: list, tear: bool = False) -> bytes:
    import struct as st
    refs = b''.join(st.pack('<II', off, len(pg)) for off, pg in pages)
    body = refs + b''.join(pg for _, pg in pages)
    size = (40 + len(body) + 511) & ~511
    body = body.ljust(size - 40, b'\0')
    h1 = P.regf.marvin32(body)
    head = b'HvLE' + st.pack('<IIIIIQ', size, 0, seq, hbins, len(pages), h1)
    h2 = P.regf.marvin32(head)
    entry = bytearray(head + st.pack('<Q', h2) + body)
    if tear:
        entry[-1] ^= 0xFF                                        # a write that never finished
    return bytes(entry)


def _log(hive: bytes, entries: list[bytes]) -> bytes:
    """A new-format log: the hive's base block (first sector, file type 6, sequence of its first entry), then entries."""
    import struct as st
    head = bytearray(hive[:512])
    first = st.unpack_from('<I', entries[0], 12)[0] if entries else 1
    st.pack_into('<II', head, 4, first, first)
    st.pack_into('<I', head, 0x1C, 6)
    st.pack_into('<I', head, 508, P.regf.base_checksum(head))
    return bytes(head) + b''.join(entries)


def _pages(hive: bytes) -> list:
    return [(o, hive[4096 + o:4096 + o + 4096]) for o in range(0, len(hive) - 4096, 4096)]


def _hbins(hive: bytes) -> int:
    return len(hive) - 4096


def test_marvin32_matches_windows():
    """A real log entry header (sizes, sequence, hashes only) and the hash-2 Windows stored for it."""
    head = bytes.fromhex('48764c45002e0000010000003f0800000030bd00020000008ab06b646104c2d7')
    assert P.regf.marvin32(head) == 0xc6ee2d15579fd132
    assert P.regf.base_checksum(b'\0' * 512) == 1, 'a zero checksum is stored as 1'


def test_regf_replay_applies_log_entries_in_sequence(tmp_path):
    old = _regf({'keys': {'K': {'values': {'v': _sz('before')}}}})
    new = _regf({'keys': {'K': {'values': {'v': _sz('after')}}, 'Grown': {'values': {'x': _sz('y' * 3000)}}}})
    assert len(new) > len(old)
    hive = tmp_path / 'SYSTEM'
    hive.write_bytes(_dirty(old, 100))
    tmp_path.joinpath('SYSTEM.LOG1').write_bytes(_log(old, [_hvle(100, _hbins(new), _pages(new))]))
    src, applied, note = P.regf.replay(str(hive), [str(tmp_path / 'SYSTEM.LOG1')], str(tmp_path / 'out'))
    assert (applied, note) == (1, None) and src == str(tmp_path / 'out')
    h = P.regf.Hive.open(src)
    assert h.values(r'\K') == {'v': 'after'} and h.values(r'\Grown') == {'x': 'y' * 3000}, 'the hive grows with the log'
    assert hive.read_bytes() == _dirty(old, 100), 'the guest file itself is never written'
    assert P.regf._base_ok(open(src, 'rb').read(4096)), 'the replayed copy has a consistent base block'


def test_regf_replay_order_follows_sequence_not_file_names(tmp_path):
    """Windows alternates between LOG1 and LOG2; the newer entries may be in either. Applying them by
    file name instead of by sequence lets an older page overwrite a newer one."""
    v0, v1, v2 = (_regf({'keys': {'K': {'values': {'v': _sz(s)}}}}) for s in ('v0', 'v1', 'v2'))
    hive = tmp_path / 'SOFTWARE'
    hive.write_bytes(_dirty(v0, 7))
    tmp_path.joinpath('SOFTWARE.LOG2').write_bytes(_log(v0, [_hvle(7, _hbins(v1), _pages(v1))]))
    tmp_path.joinpath('SOFTWARE.LOG1').write_bytes(_log(v0, [_hvle(8, _hbins(v2), _pages(v2))]))
    for order in (['LOG1', 'LOG2'], ['LOG2', 'LOG1']):
        src, applied, _ = P.regf.replay(str(hive), [str(tmp_path / f'SOFTWARE.{x}') for x in order], str(tmp_path / 'out'))
        assert applied == 2 and P.regf.Hive.open(src).values(r'\K') == {'v': 'v2'}, order


def test_regf_replay_stops_where_windows_would(tmp_path):
    v0, v1, v2 = (_regf({'keys': {'K': {'values': {'v': _sz(s)}}}}) for s in ('v0', 'v1', 'v2'))
    hive, log, out = tmp_path / 'H', tmp_path / 'H.LOG1', str(tmp_path / 'out')

    def run(base, entries, seq=None):
        hive.write_bytes(base)
        log.write_bytes(_log(v0, entries))
        src, applied, note = P.regf.replay(str(hive), [str(log)], out)
        return P.regf.Hive.open(src).values(r'\K')['v'], applied, note

    assert run(_regf({'keys': {'K': {'values': {'v': _sz('v0')}}}}), [_hvle(1, _hbins(v1), _pages(v1))]) == ('v0', 0, None), \
        'a cleanly closed hive ignores later log entries'
    assert run(_dirty(v0, 5), [_hvle(5, _hbins(v1), _pages(v1)), _hvle(6, _hbins(v2), _pages(v2), tear=True)])[:2] == ('v1', 1), \
        'a torn entry and everything after it are not applied'
    assert run(_dirty(v0, 5), [_hvle(5, _hbins(v1), _pages(v1)), _hvle(7, _hbins(v2), _pages(v2))])[:2] == ('v1', 1), \
        'a gap in the sequence ends the replay'
    v, applied, note = run(_dirty(v0, 5), [_hvle(3, _hbins(v2), _pages(v2))])
    assert (v, applied) == ('v0', 0) and 'no transaction log continues it' in note, 'a stale log is not applied'
    v, applied, note = run(_dirty(v0, 5), [_hvle(5, _hbins(v1), [(1 << 30, b'\0' * 4096)])])
    assert (v, applied) == ('v0', 0), 'a page outside the hive bins ends the replay'


def test_inventory_replays_dirty_hives(tmp_path):
    import struct as st

    def software(build):
        return _regf({'keys': {'Microsoft': {'keys': {'Windows NT': {'keys': {'CurrentVersion': {'values': {
            'ProductName': _sz('Windows Server 2016 Standard'), 'CurrentBuild': _sz('14393'), 'UBR': (4, st.pack('<I', build))}}}}}}}})
    cfg = tmp_path / 'Windows' / 'System32' / 'config'
    cfg.mkdir(parents=True)
    old, new = software(6529), software(9784)
    cfg.joinpath('SOFTWARE').write_bytes(_dirty(old, 40))
    cfg.joinpath('SOFTWARE.LOG1').write_bytes(_log(old, [_hvle(40, _hbins(new), _pages(new))]))
    cfg.joinpath('SYSTEM').write_bytes(_dirty(_regf({'keys': {'Select': {'values': {'Current': (4, st.pack('<I', 1))}}}}), 9))
    (tmp_path / 'scratch').mkdir()
    notes = []
    s = P.inventory.windows_isolated(str(tmp_path), str(tmp_path / 'scratch'), notes)
    assert s['os']['UBR'] == 9784, 'the update only in the log is what the scan sees'
    assert notes == ['SYSTEM: hive not cleanly closed and no transaction log continues it; read as last written'], notes


# ----------------------------------------------------------------------------- key store
GOOD_RP = '111111-222222-333333-444444-555555-666666-000000-121121'     # every group a multiple of 11, below 11 * 65536
KID = '4A3B9C1D-2E5F-4071-8899-AABBCCDDEEFF'
VM1 = '582b9334-b635-45e2-9349-8d812b7fa824'


def test_recovery_passwords_and_key_ids_are_checked():
    assert P.keystore.valid_recovery_password(GOOD_RP)
    assert not P.keystore.valid_recovery_password('111111-222222-333333-444444-555555-666666-000000-121122'), 'not a multiple of 11'
    assert not P.keystore.valid_recovery_password('999999-222222-333333-444444-555555-666666-777777-888888'), '11 * 65536 and above'
    assert not P.keystore.valid_recovery_password('111111-222222')
    assert P.keystore.normal_key_id('{' + KID.lower() + '}') == KID and P.keystore.normal_key_id('nope') is None


def test_the_store_is_write_only_and_encrypted_at_rest(tmp_path):
    ks = P.keystore.KeyStore(str(tmp_path))
    r = ks.put({'kind': 'bitlocker', 'key_id': '{' + KID.lower() + '}', 'secret': GOOD_RP, 'comment': 'W11 C:'})
    assert r['result'] == 'added' and r['key']['key_id'] == KID and r['key']['hint'] == '…121121'
    assert ks.put({'kind': 'luks', 'vm': VM1, 'secret': 'correct horse'})['key']['hint'] == '13 characters'
    listed = ks.list()
    assert len(listed) == 2 and not any('secret' in e for e in listed), 'the list never carries a key'
    assert GOOD_RP not in json.dumps(listed) and 'correct horse' not in json.dumps(listed)
    raw = (tmp_path / P.keystore.STORE_FILE).read_bytes()
    assert GOOD_RP.encode() not in raw and b'correct horse' not in raw, 'encrypted at rest'
    assert oct(os.stat(tmp_path / P.keystore.KEY_FILE).st_mode & 0o777) == '0o600'
    # same key ID again = replace; the same passphrase again = unchanged; a second passphrase for the VM = added
    other = '000000-111111-222222-333333-444444-555555-666666-000000'
    assert ks.put({'kind': 'bitlocker', 'key_id': KID, 'secret': other})['result'] == 'replaced'
    assert ks.put({'kind': 'luks', 'vm': VM1, 'secret': 'correct horse'})['result'] == 'unchanged'
    assert ks.put({'kind': 'luks', 'vm': VM1, 'secret': 'battery staple'})['result'] == 'added'
    again = P.keystore.KeyStore(str(tmp_path))                  # a restart reads the file back
    assert sorted(again.keys_for(key_ids=[KID.lower()], vm=VM1)) == sorted([other, 'correct horse', 'battery staple'])
    assert all(e['last_used'] for e in again.list()), 'use is recorded'
    assert again.keys_for(key_ids=['00000000-0000-0000-0000-000000000000']) == []
    assert again.delete(listed[1]['id']) and not again.delete('nope')
    with pytest.raises(P.keystore.KeyStoreError, match='recovery password'):
        ks.put({'kind': 'bitlocker', 'key_id': KID, 'secret': '123'})
    with pytest.raises(P.keystore.KeyStoreError, match='UUID'):
        ks.put({'kind': 'luks', 'vm': 'RDS01', 'secret': 'x'})


def test_the_proxy_in_hcms_own_stack_holds_no_keys(tmp_path):
    ks = P.keystore.KeyStore(str(tmp_path), enabled=False)
    with pytest.raises(P.keystore.KeyStoreDisabled, match='separate proxy VM'):
        ks.put({'kind': 'luks', 'vm': VM1, 'secret': 'x'})
    assert ks.keys_for(key_ids=[KID], vm=VM1) == [] and ks.summary() == {'enabled': False}
    assert P.config.Config().keystore is True


def test_csv_import_reports_per_line_without_echoing_a_key(tmp_path):
    ks = P.keystore.KeyStore(str(tmp_path))
    text = ('\ufeffComputer;ID;Recovery Password\n'
            f'W11B;{{{KID}}};{GOOD_RP}\n'
            f'W11B;{KID};{GOOD_RP}\n'                                    # same line twice
            'W11C;not-a-guid;123\n'
            '\n')
    dry = ks.import_csv(text, dry_run=True)
    assert dry['counts'] == {'imported': 1, 'duplicate': 1, 'invalid': 1}
    assert [l['line'] for l in dry['lines']] == [2, 3, 4] and dry['lines'][0]['ref'] == KID
    assert GOOD_RP not in json.dumps(dry) and '121121' not in json.dumps(dry), 'the report never shows a key'
    assert ks.list() == [], 'a dry run stores nothing'
    real = ks.import_csv(text, dry_run=False)
    assert real['counts']['imported'] == 1 and len(ks.list()) == 1 and ks.list()[0]['comment'] == 'W11B'
    luks = ks.import_csv('VM,Passphrase\nbtest05,open sesame\nghost,x\n', dry_run=False, vm_names={'BTEST05': VM1})
    assert luks['counts'] == {'imported': 1, 'invalid': 1} and luks['lines'][0]['ref'] == VM1
    assert 'no VM with that name' in luks['lines'][1]['reason'] and 'x' not in luks['lines'][1]['ref'].replace('ghost', '')
    with pytest.raises(P.keystore.KeyStoreError, match='no key column'):
        ks.import_csv('a,b\n1,2\n')


def test_the_scan_unlocks_with_stored_keys_and_its_mount_serves_the_inventory_only(flr):
    seen, good = _crypt_run(flr, good=GOOD_RP)
    flr.mm.keystore = P.keystore.KeyStore(flr.cfg.data_dir)
    flr.mm.keystore.put({'kind': 'bitlocker', 'key_id': KID, 'secret': good})
    u = 'ffff6666-0000-0000-0000-000000000000'; _clone_device(flr, u)
    plain = flr.mm.mount_devices([u], wait_seconds=1)
    assert plain.locked and plain.locked[0]['reason'] == 'key needed', 'stored keys only when asked for'
    flr.mm.unmount(plain.id)
    flr.run.dms = []
    m = flr.mm.mount_devices([u], wait_seconds=1, stored_keys_vm=VM1)
    assert [f['name'] for f in m.filesystems] == ['disk1-p1', 'disk1-p2'] and m.inventory_only
    assert good + '\n' in seen['inputs'] and not any(good in ' '.join(c) for c in seen['cmds'])
    for call in (lambda: flr.mm.ls(m.id, '/'), lambda: flr.mm.open_file(m.id, '/disk1-p1/etc/hostname'),
                 lambda: b''.join(flr.mm.iter_zip(m.id, ['/disk1-p1'])), lambda: flr.mm.iso_size(m.id, ['/disk1-p1'])):
        with pytest.raises(P.mounts.InventoryOnly):
            call()
    app = P.api.create_app(flr.cfg, types.SimpleNamespace(backend=P.images.FileBackend(), list=lambda: [], get=lambda i: None, jobs={}),
                           flr.mm, keystore=flr.mm.keystore)
    c = app.test_client(); H = {'Authorization': 'Bearer t0k'}
    for path in (f'/mounts/{m.id}/ls?path=/', f'/mounts/{m.id}/file?path=/disk1-p1/etc/hostname',
                 f'/mounts/{m.id}/zip?paths=/disk1-p1', f'/mounts/{m.id}/iso?paths=/disk1-p1'):
        r = c.get(path, headers=H)
        assert r.status_code == 403 and 'stored keys' in r.get_json()['error'], path
    assert c.get(f'/mounts/{m.id}/inventory', headers=H).status_code == 200, 'the scan still reads it'
    flr.mm.unmount(m.id)
    # a point on a target (file-level recovery) never gets stored keys
    r = c.post('/mounts', json={'target': {'uri': 'smb://nas/share/hcm'}, 'chain_dir': 'F/v_vm-1.chain', 'seq': 0, 'stored_keys_vm': VM1}, headers=H)
    assert r.status_code == 400 and 'only with devices' in r.get_json()['error']


def test_key_routes_never_return_a_key(tmp_path, flr):
    ks = P.keystore.KeyStore(str(tmp_path / 'k'))
    eng = types.SimpleNamespace(backend=P.images.FileBackend(), list=lambda: [], get=lambda i: None, jobs={})
    c = P.api.create_app(flr.cfg, eng, flr.mm, keystore=ks).test_client(); H = {'Authorization': 'Bearer t0k'}
    assert c.post('/keys', json={'kind': 'bitlocker', 'key_id': KID, 'secret': GOOD_RP}).status_code == 401
    r = c.post('/keys', json={'kind': 'bitlocker', 'key_id': KID, 'secret': GOOD_RP}, headers=H)
    assert r.status_code == 200 and GOOD_RP not in r.get_data(as_text=True)
    r = c.get('/keys', headers=H)
    assert r.status_code == 200 and len(r.get_json()) == 1 and GOOD_RP not in r.get_data(as_text=True)
    assert c.post('/keys', json={'kind': 'bitlocker', 'key_id': KID, 'secret': '1'}, headers=H).status_code == 400
    r = c.post('/keys/import', json={'csv': f'ID,Password\n{KID},{GOOD_RP}\n'}, headers=H)
    assert r.get_json()['dry_run'] is True and GOOD_RP not in r.get_data(as_text=True)
    assert c.delete(f"/keys/{c.get('/keys', headers=H).get_json()[0]['id']}", headers=H).status_code == 200
    assert c.delete('/keys/nope', headers=H).status_code == 404
    off = P.api.create_app(flr.cfg, eng, flr.mm, keystore=P.keystore.KeyStore(str(tmp_path / 'o'), enabled=False)).test_client()
    r = off.get('/keys', headers=H)
    assert r.status_code == 409 and r.get_json()['keystore'] is False and 'separate proxy VM' in r.get_json()['error']


# ----------------------------------------------------------------------------- mitigation checks (checks.py)
def test_checks_that_could_read_secrets_are_refused():
    V = P.checks.validate
    ok = V({'id': 'a', 'kind': 'registry_value', 'key': r'HKEY_LOCAL_MACHINE\SYSTEM\CurrentControlSet\Services\LanmanServer\Parameters',
            'value': 'SMB1', 'op': 'equals', 'expect': '0'})
    assert ok['hive'] == 'system' and ok['path'] == r'\CurrentControlSet\Services\LanmanServer\Parameters'
    assert V({'kind': 'config_line', 'path': '/etc/pam.d/common-password', 'text': 'x  y', 'op': 'present'})['text'] == 'x y'
    for bad, why in [
        ({'kind': 'registry_value', 'key': r'HKLM\SECURITY\Policy', 'value': 'x', 'expect': '1'}, 'SOFTWARE or HKLM'),
        ({'kind': 'registry_value', 'key': r'HKCU\Software\X', 'value': 'x', 'expect': '1'}, 'SOFTWARE or HKLM'),
        ({'kind': 'registry_value', 'key': r'HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon', 'value': 'DefaultPassword', 'expect': 'x'}, 'secret'),
        ({'kind': 'registry_value', 'key': r'HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon', 'value': 'DefaultUserName', 'expect': 'x'}, 'secret'),
        ({'kind': 'registry_value', 'key': r'HKLM\SOFTWARE\App', 'value': 'ClientSecret', 'expect': 'x'}, 'secret'),
        ({'kind': 'registry_value', 'key': r'HKLM\SOFTWARE\App', 'value': 'v', 'op': 'equals'}, 'expected value'),
        ({'kind': 'config_line', 'path': '/etc/shadow', 'text': 'root:x', 'op': 'present'}, 'secrets'),
        ({'kind': 'config_line', 'path': '/root/.ssh/authorized_keys', 'text': 'x', 'op': 'present'}, 'secrets'),
        ({'kind': 'config_line', 'path': '/etc/ssl/private/site.key', 'text': 'x', 'op': 'present'}, 'secrets'),
        ({'kind': 'config_line', 'path': '/etc/*/sshd_config', 'text': 'x', 'op': 'present'}, 'last part'),
        ({'kind': 'config_line', 'path': 'etc/ssh/sshd_config', 'text': 'x', 'op': 'present'}, 'absolute'),
        ({'kind': 'config_line', 'path': '/etc/../root/x', 'text': 'x', 'op': 'present'}, 'absolute'),
        ({'kind': 'shell', 'cmd': 'id'}, 'kind'),
    ]:
        with pytest.raises(P.checks.CheckError, match=why):
            V(bad)


def test_registry_checks_answer_without_returning_the_value(tmp_path):
    root, open_hive, _ = _windows(tmp_path)
    reg = lambda i, key, value, op='equals', expect=None: P.checks.validate({'id': i, 'kind': 'registry_value', 'key': key, 'value': value, 'op': op, 'expect': expect})
    checks = [reg('spooler', r'HKLM\SYSTEM\CurrentControlSet\Services\Spooler', 'Start', expect='4'),
              reg('spooler_hex', r'HKLM\SYSTEM\CurrentControlSet\Services\Spooler', 'Start', expect='0x2'),
              reg('build', r'HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion', 'EditionID', expect='serverdatacenter'),
              reg('gone', r'HKLM\SOFTWARE\Policies\Nothing', 'X', op='absent'),
              reg('missing', r'HKLM\SOFTWARE\Policies\Nothing', 'X', expect='1'),
              reg('present', r'HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion', 'UBR', op='absent')]
    inv = P.inventory.collect([{'name': 'disk1-p2', 'fstype': 'ntfs', 'mountpoint': str(root)}], str(tmp_path), open_hive=open_hive, checks=checks)
    got = {k: (v['holds'], v['detail']) for k, v in inv['checks'].items()}
    assert got['spooler'] == (True, r'HKLM\SYSTEM\CurrentControlSet\Services\Spooler\Start = 4'), 'CurrentControlSet = the current one (002 here)'
    assert got['spooler_hex'] == (False, r'HKLM\SYSTEM\CurrentControlSet\Services\Spooler\Start: value differs from 0x2'), 'differs, the read value is not told'
    assert got['build'][0] is True and got['gone'][0] is True
    assert got['missing'] == (False, r'HKLM\SOFTWARE\Policies\Nothing\X: key not found') and got['present'][0] is False
    assert '_checks' not in inv['systems'][0] and '9140' not in json.dumps(inv['checks']), 'answers stay out of the inventory'


def test_config_line_checks_ignore_comments_and_cannot_tell_without_the_file(tmp_path):
    root = _guest(tmp_path)
    (root / 'etc' / 'ssh' / 'sshd_config.d').mkdir(parents=True)
    (root / 'etc' / 'ssh' / 'sshd_config').write_text('#PermitRootLogin yes\n  Port   22\n')
    (root / 'etc' / 'ssh' / 'sshd_config.d' / '50-hcm.conf').write_text('PermitRootLogin   no\n')
    os.symlink('/etc/shadow', root / 'etc' / 'ssh' / 'sshd_config.d' / 'evil.conf')      # a link out of the guest is never read
    line = lambda i, path, text, op='present': P.checks.validate({'id': i, 'kind': 'config_line', 'path': path, 'text': text, 'op': op})
    checks = [line('port', '/etc/ssh/sshd_config', 'port 22'),
              line('root_main', '/etc/ssh/sshd_config', 'PermitRootLogin yes', 'absent'),
              line('root_d', '/etc/ssh/sshd_config.d/*.conf', 'permitrootlogin no'),
              line('typo', '/etc/ssh/sshd_confg', 'x', 'absent'),
              P.checks.validate({'id': 'reg', 'kind': 'registry_value', 'key': r'HKLM\SOFTWARE\X', 'value': 'v', 'op': 'absent'})]
    inv = P.inventory.collect([{'name': 'r', 'fstype': 'ext4', 'mountpoint': str(root)}], str(tmp_path), checks=checks)
    c = inv['checks']
    assert c['port']['holds'] is True and c['root_main']['holds'] is True, 'a commented line does not count'
    assert c['root_d'] == {'holds': True, 'detail': '/etc/ssh/sshd_config.d/*.conf: line present'}
    assert c['typo'] == {'holds': None, 'detail': '/etc/ssh/sshd_confg: file not found'}, 'a wrong path never makes "absent" hold'
    assert c['reg'] == {'holds': None, 'detail': 'no Windows system read'}


def test_the_inventory_route_answers_checks_and_refuses_too_many(flr):
    app = P.api.create_app(flr.cfg, types.SimpleNamespace(backend=P.images.FileBackend(), list=lambda: [], get=lambda i: None, jobs={}), flr.mm)
    c = app.test_client(); H = {'Authorization': 'Bearer t0k'}
    m = flr.mm.mount({'uri': 'smb://nas/share/hcm'}, 'F/v_vm-1.chain', 0)
    body = {'seconds': 60, 'checks': [{'id': 'h', 'kind': 'config_line', 'path': '/etc/hostname', 'text': 'exptest', 'op': 'present'},
                                     {'id': 's', 'kind': 'config_line', 'path': '/etc/shadow', 'text': 'root', 'op': 'present'}]}
    r = c.post(f'/mounts/{m.id}/inventory', json=body, headers=H)
    assert r.status_code == 200
    got = r.get_json()['checks']
    assert got['s']['holds'] is None and got['s']['detail'].startswith('refused:'), 'a refused check never fails the read'
    assert c.get(f'/mounts/{m.id}/inventory?seconds=60', headers=H).status_code == 200 and 'checks' not in c.get(f'/mounts/{m.id}/inventory', headers=H).get_json()
    r = c.post(f'/mounts/{m.id}/inventory', json={'checks': [body['checks'][0]] * 26}, headers=H)
    assert r.status_code == 400
    flr.mm.unmount(m.id)


def test_registry_checks_run_in_the_limited_child_on_real_hives(tmp_path):
    import struct as st
    cfg = tmp_path / 'Windows' / 'System32' / 'config'; cfg.mkdir(parents=True)
    cfg.joinpath('SOFTWARE').write_bytes(_regf({'keys': {'Policies': {'keys': {'Hcm': {'values': {'Mode': _sz('Strict')}}}}}}))
    cfg.joinpath('SYSTEM').write_bytes(_regf({'keys': {'Select': {'values': {'Current': (4, st.pack('<I', 1))}},
                                                       'ControlSet001': {'keys': {'Services': {'keys': {'LanmanServer': {'keys': {'Parameters': {'values': {
                                                           'SMB1': (4, st.pack('<I', 0))}}}}}}}}}}))
    checks = [P.checks.validate({'id': 'smb1', 'kind': 'registry_value', 'key': r'HKLM\SYSTEM\CurrentControlSet\Services\LanmanServer\Parameters', 'value': 'SMB1', 'expect': '0'}),
              P.checks.validate({'id': 'mode', 'kind': 'registry_value', 'key': r'HKLM\SOFTWARE\Policies\Hcm', 'value': 'Mode', 'expect': 'strict'})]
    inv = P.inventory.collect([{'name': 'w', 'fstype': 'ntfs', 'mountpoint': str(tmp_path)}], str(tmp_path), checks=checks)
    assert inv['checks']['smb1']['holds'] is True and inv['checks']['mode']['holds'] is True, inv


def test_a_registry_number_matches_however_the_admin_writes_it():
    same = P.checks._same
    for written in ('4', '04', '0x4', '0X04', ' 4 '):
        assert same(4, written), written
    assert not same(4, '5') and not same(4, 'four') and not same(4, '')
    assert same('Enabled', 'enabled') and same(['a', 'B'], 'a, b') and same(b'\x01\xff', '01 FF')
