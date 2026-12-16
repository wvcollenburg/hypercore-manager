"""backup/api.py — request validation of the backup service's REST API (the dashboard checks rights, this
service checks that what it is asked for exists and stays inside the caller's folder)."""
import importlib
import os
import sys
import types

import pytest

_BACKUP = os.path.join(os.path.dirname(__file__), '..', 'backup')
_CLASH = ('config', 'db', 'log', 'api', 'hypercore', 'jobs', 'scheduler', 'incremental', 'vulnscan', 'vulnmatch', 'proxy_client', 'manifest_names',
          'policies', 'recurrence')


def _import():
    saved = {n: sys.modules.pop(n) for n in _CLASH if n in sys.modules}
    sys.path.insert(0, _BACKUP)
    try:
        api = importlib.import_module('api')
    finally:
        sys.path.remove(_BACKUP)
        for n in _CLASH:
            sys.modules.pop(n, None)
        sys.modules.update(saved)
    return api


api = _import()
jobs = api.jobs
CID = '3090c567-4393-454d-ae79-cf98fe087949'
OTHER = '6a1d1d5e-0d7e-4c55-9a43-1f3e1c3b9b10'
FOLDER = 'aaaaaaaa-0000-4000-8000-000000000001'


class _HC:
    def __init__(self, vms): self.vms = vms
    def get_vm(self, u):
        if u not in self.vms:
            raise api.HyperCoreError(f'VM {u} not found on the cluster')
        return self.vms[u]
    def list_vms(self): return list(self.vms.values())


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setitem(api.app.config, 'API_TOKEN', '')
    cluster = types.SimpleNamespace(cluster_id=CID, folder_id=FOLDER, folder_name='Prod', name='prod')
    monkeypatch.setattr(api.cluster_registry, 'get', lambda cid: cluster if cid == CID else None)
    monkeypatch.setattr(api.jobs, 'client_for', lambda cid: _HC({'vm-1': {'uuid': 'vm-1', 'name': 'dc01'},
                                                                 'px': {'uuid': 'px', 'name': 'hcm-proxy'}}))
    monkeypatch.setattr(api.jobs, 'location_for_cluster',
                        lambda cid: {'base': 'smb://nas/backups/Prod', 'user': 'svc', 'password': 'pw', 'share_name': 'NAS',
                                     'tenant': 'Prod', 'prune_path': None})
    monkeypatch.setattr(api.scheduler, 'sync_jobs', lambda: 0)
    monkeypatch.setattr(api.scheduler, 'run_import', lambda iid: None)
    added = []
    fake = types.SimpleNamespace(
        get_proxies=lambda cid, enabled_only=False: [{'vm_uuid': 'px'}],
        is_proxy_vm=lambda cid, u: u == 'px',
        add_schedule=lambda **k: added.append(k) or 7,
        folder_of_cluster=lambda cid: (True, FOLDER),
        folder_clusters=lambda f: [{'cluster_id': CID}],
        get_policy=lambda pid: {'id': pid, 'folder_id': FOLDER, 'kind': 'incremental', 'retention': 7, 'compress': False,
                                'full_every_n': 14, 'retention_days': None},
        plan_for_vm=lambda cid, u: None, assign_plan=lambda sid, pid: None,
        get_schedule=lambda sid: {'id': sid, 'cluster_id': OTHER, 'path_uri_base': 'smb://othernas/share', 'smb_user': 'them',
                                  'smb_pass_enc': 'x'},
        decrypt_password=lambda t: 'their-secret',
        add_import=lambda *a: added.append(('import', a)) or 3,
    )
    monkeypatch.setattr(api, 'db', fake)
    c = api.app.test_client()
    c.added = added
    return c


def test_a_plan_for_a_vm_that_does_not_exist_is_refused(client):
    r = client.post('/api/v1/plans', json={'cluster_id': CID, 'vm_uuid': 'nope', 'vm_name': 'x', 'mode': 'incremental'})
    assert r.status_code == 404 and client.added == []


def test_a_plan_takes_the_vm_name_from_hypercore_not_from_the_request(client):
    r = client.post('/api/v1/plans', json={'cluster_id': CID, 'vm_uuid': 'vm-1', 'vm_name': '../other', 'mode': 'incremental'})
    assert r.status_code == 201
    assert client.added[0]['vm_name'] == 'dc01' and client.added[0]['vm_uuid'] == 'vm-1'


def test_a_schedule_member_that_does_not_exist_is_refused(client):
    r = client.post(f'/api/v1/policies/1/members?cluster={CID}', json={'cluster_id': CID, 'vm_uuid': 'nope', 'vm_name': 'x'})
    assert r.status_code == 404 and client.added == []
    r = client.post(f'/api/v1/policies/1/members?cluster={CID}', json={'cluster_id': CID, 'vm_uuid': 'vm-1', 'vm_name': 'spoofed'})
    assert r.status_code == 201 and client.added[0]['vm_name'] == 'dc01'


def test_a_backup_proxy_vm_cannot_be_backed_up(client):
    """It holds the key store: a lost proxy is redeployed, never restored (plans/PLAN-vuln-scan.md)."""
    r = client.post('/api/v1/plans', json={'cluster_id': CID, 'vm_uuid': 'px', 'mode': 'incremental'})
    assert r.status_code == 400 and 'proxies are not backed up' in r.get_json()['error']
    r = client.post(f'/api/v1/policies/1/members?cluster={CID}', json={'cluster_id': CID, 'vm_uuid': 'px'})
    assert r.status_code == 400 and client.added == []


def test_an_import_cannot_use_a_saved_location_of_another_folder(client):
    """known_id named any plan install-wide, and its stored SMB credentials were used."""
    for path in ('/api/v1/import/browse?cluster=' + CID, '/api/v1/import/start'):
        r = client.post(path, json={'cluster_id': CID, 'known_id': 99, 'source_folder': 'dc01_20260101-030000'})
        assert r.status_code == 400, path
    assert client.added == []


@pytest.mark.parametrize('folder', ['../Other', 'a/b', 'a\\b', '..'])
def test_an_import_folder_must_be_one_name(client, folder):
    r = client.post('/api/v1/import/start', json={'cluster_id': CID, 'source_folder': folder})
    assert r.status_code == 400 and client.added == []


def test_a_typed_source_outside_the_folder_target_needs_its_own_credentials(client):
    r = client.post('/api/v1/import/start', json={'cluster_id': CID, 'source_uri': 'smb://othernas/share/Other/dc01_x'})
    assert r.status_code == 400 and client.added == []
    r = client.post('/api/v1/import/start', json={'cluster_id': CID, 'source_folder': 'web01_20260101-030000'})
    assert r.status_code == 201, 'the folder target itself needs nothing extra'


def test_a_target_that_still_holds_chains_cannot_be_deleted(monkeypatch):
    """Deleting it set chains.target_id NULL: the catalogue lost where the data was, the data stayed."""
    monkeypatch.setitem(api.app.config, 'API_TOKEN', '')
    deleted = []
    monkeypatch.setattr(api, 'db', types.SimpleNamespace(chains_on_target=lambda sid: {3: 2}.get(sid, 0),
                                                         delete_share=deleted.append))
    c = api.app.test_client()
    r = c.delete('/api/v1/targets/3')
    assert r.status_code == 409 and '2 backup chain' in r.get_json()['error'] and deleted == []
    assert c.delete('/api/v1/targets/4').status_code == 200 and deleted == [4]


@pytest.mark.parametrize('busy, word', [('run', 'backup'), ('plan', 'backup'), ('restore', 'restore'), ('mount', 'file recovery')])
def test_a_chain_in_use_cannot_be_deleted(monkeypatch, busy, word):
    monkeypatch.setitem(api.app.config, 'API_TOKEN', '')
    calls = []
    monkeypatch.setattr(api, 'db', types.SimpleNamespace(
        get_chain=lambda cid: {'id': cid, 'status': 'active', 'plan_id': 4, 'cluster_id': CID, 'target_id': None},
        chain_work=lambda cid: {'runs': int(busy == 'run'), 'restores': int(busy == 'restore')},
        plan_run_active=lambda pid: busy == 'plan',
        get_points=lambda cid: [], update_chain=lambda *a, **k: calls.append('deleted')))
    monkeypatch.setattr(api.flr, 'list_mounts', lambda cid=None: [{'chain_id': 5}] if busy == 'mount' else [])
    r = api.app.test_client().delete('/api/v1/chains/5')
    assert r.status_code == 409 and word in r.get_json()['error'] and calls == []


def test_bad_input_is_a_400_not_a_500(client, monkeypatch):
    for path, body in (('/api/v1/plans', {'cluster_id': 5}), ('/api/v1/plans', {'cluster_id': ['x']}),
                       ('/api/v1/import/start', {'cluster_id': {'a': 1}}), ('/api/v1/proxies', {'cluster_id': 7}),
                       ('/api/v1/policies/preview', {'count': 'many'})):
        r = client.post(path, json=body)
        assert r.status_code == 400, (path, body, r.status_code)
    assert client.get(f'/api/v1/vmedit/changes?cluster={CID}&limit=abc').status_code == 400
    # a restore onto a cluster id that is no uuid, and removing a test VM without a valid cluster
    api.db.get_point = lambda pid: {'id': pid, 'chain_id': 1, 'status': 'ok'}
    api.db.get_chain = lambda cid: {'id': 1, 'status': 'active', 'cluster_id': CID, 'vm_name': 'dc01', 'target_id': None}
    r = client.post('/api/v1/restores', json={'point_id': 4, 'target_cluster_id': "x' OR 1=1"})
    assert r.status_code == 400
    api.db.get_test_plan = lambda pid: {'id': pid, 'folder_id': FOLDER}
    r = client.delete(f'/api/v1/test-plans/1/vms?cluster={CID}', json={'cluster_id': 'nope', 'vm_uuid': 'v'})
    assert r.status_code == 400


def test_a_missing_file_in_file_recovery_is_a_404(monkeypatch):
    monkeypatch.setitem(api.app.config, 'API_TOKEN', '')

    def stream(mid, kind, params):
        raise api.ProxyError('proxy returned 404')
    monkeypatch.setattr(api.flr, 'stream', stream)
    monkeypatch.setattr(api.flr, 'ls', lambda mid, path: (_ for _ in ()).throw(api.ProxyError('proxy returned 404: no such path')))
    c = api.app.test_client()
    r = c.get('/api/v1/flr/mounts/m1/file?path=/nope.txt')
    assert r.status_code == 404 and r.get_json()['error'] == 'file not found in the restore point'
    assert c.get('/api/v1/flr/mounts/m1/ls?path=/nope').status_code == 404


def test_error_texts_name_places_that_exist_in_the_ui():
    """"Settings → Shares" and "Settings → Clusters → Proxies" are gone since 1.4.0; the labels named must exist."""
    import glob
    import re
    root = os.path.join(os.path.dirname(__file__), '..')
    own = ('cluster_registry.py', 'hcm_crypto.py', 'hypercore_session.py')          # synced copies, not ours
    texts = ''.join(open(p, encoding='utf-8').read() for p in glob.glob(os.path.join(root, 'backup', '*.py'))
                    if os.path.basename(p) not in own)
    assert 'Settings → Shares' not in texts and 'Clusters → Proxies' not in texts
    en = open(os.path.join(root, 'dashboard', 'static', 'lang', 'en.js'), encoding='utf-8').read()
    for label in ('Targets', 'Backup target', 'Backup proxies'):
        assert re.search(r':\s*"' + re.escape(label) + '"', en), label
    assert 'Settings → Targets → Backup proxies' in texts and "Backup target in the folder's menu" in texts


def test_run_import_puts_the_folder_credentials_only_into_its_own_directory(monkeypatch):
    seen = []

    class HC:
        def import_vm(self, uri, name=None):
            seen.append(uri)
            return 'tag', 'new'
    monkeypatch.setattr(jobs, 'client_for', lambda cid: HC())
    monkeypatch.setattr(jobs, 'wait_for_task', lambda *a: None)
    monkeypatch.setattr(jobs, 'location_for_cluster', lambda cid: {'base': 'smb://nas/backups/Prod', 'user': 'svc', 'password': 'pw'})
    imports = {1: {'id': 1, 'cluster_id': CID, 'cluster_name': 'prod', 'source_uri': 'smb://nas/backups/Prod/dc01_x',
                   'smb_user': None, 'smb_pass_enc': None, 'target_name': ''},
               2: {'id': 2, 'cluster_id': CID, 'cluster_name': 'prod', 'source_uri': 'smb://evil/share/dc01_x',
                   'smb_user': None, 'smb_pass_enc': None, 'target_name': ''},
               3: {'id': 3, 'cluster_id': CID, 'cluster_name': 'prod', 'source_uri': 'smb://nas/backups/Prod/../Other/dc01_x',
                   'smb_user': None, 'smb_pass_enc': None, 'target_name': ''}}
    monkeypatch.setattr(jobs, 'db', types.SimpleNamespace(get_import=imports.get, update_import=lambda *a, **k: None))
    for i in (1, 2, 3):
        jobs.run_import(i)
    assert seen == ['smb://svc:pw@nas/backups/Prod/dc01_x', 'smb://evil/share/dc01_x', 'smb://nas/backups/Prod/../Other/dc01_x']


def test_the_verify_view_says_which_points_were_healed():
    """Proxy 0.6.5 re-takes, once, the checksums a prune by an older proxy left stale, and reports the points
    as `healed`; the view dropped the key, so nothing showed that the chain had been healed."""
    entry = {'state': 'done', 'result': {'ok': True, 'failed': {}, 'bytes': 1, 'duration_s': 2, 'healed': ['base', 'delta-0005']}}
    assert api._verify_view(15, entry)['healed'] == ['base', 'delta-0005']
    assert api._verify_view(15, {'state': 'done', 'result': {'ok': True}})['healed'] == []


# ---------------------------------------------------------------------- media (1.9.0)
class _MediaHC:
    """HyperCore's ISOs and disks, with the uploads that reach it."""
    def __init__(self, fail_upload=False):
        self.isos = [{'uuid': '11111111-1111-4111-8111-111111111111', 'name': 'have.iso', 'size': 5, 'readyForInsert': True,
                      'path': 'scribe/11111111-1111-4111-8111-111111111111'}]
        self.vms = [{'name': 'web01', 'blockDevs': [{'type': 'IDE_CDROM', 'path': 'scribe/11111111-1111-4111-8111-111111111111'}]}]
        self.fail_upload, self.uploaded, self.deleted = fail_upload, [], []
    def list_isos(self): return self.isos
    def _request(self, method, path, **kw):
        if path == '/VirtualDisk': return []
        if path == '/VirDomain': return self.vms
        return {}
    def create_iso(self, name, size):
        self.isos.append({'uuid': '22222222-2222-4222-8222-222222222222', 'name': name, 'size': size, 'path': 'scribe/2'})
        return '22222222-2222-4222-8222-222222222222'
    def upload_iso(self, uuid, stream, size):
        data = b''.join(stream)
        if self.fail_upload:
            raise api.HyperCoreError('connection reset')
        self.uploaded.append((uuid, data))
    def ready_iso(self, uuid): return ''
    def delete_iso(self, uuid):
        self.deleted.append(uuid)
        return ''


@pytest.fixture
def media_hc(client, monkeypatch):
    hc = _MediaHC()
    monkeypatch.setattr(api.jobs, 'client_for', lambda cid: hc)
    return hc


def test_media_list_says_which_vms_hold_an_iso(client, media_hc):
    d = client.get(f'/api/v1/media?cluster={CID}').get_json()
    assert d['isos'][0]['in_use'] == ['web01'] and d['disks'] == []


def test_an_iso_upload_streams_into_the_cluster(client, media_hc):
    r = client.put(f'/api/v1/media/upload?cluster={CID}&kind=iso&name=new.iso', data=b'abc', headers={'Content-Type': 'application/octet-stream'})
    assert r.status_code == 201 and media_hc.uploaded == [('22222222-2222-4222-8222-222222222222', b'abc')]


def test_a_name_already_on_the_cluster_is_refused(client, media_hc):
    r = client.put(f'/api/v1/media/upload?cluster={CID}&kind=iso&name=HAVE.iso', data=b'abc')
    assert r.status_code == 409 and media_hc.uploaded == []


def test_a_failed_upload_leaves_no_half_iso_behind(client, monkeypatch):
    hc = _MediaHC(fail_upload=True)
    monkeypatch.setattr(api.jobs, 'client_for', lambda cid: hc)
    r = client.put(f'/api/v1/media/upload?cluster={CID}&kind=iso&name=new.iso', data=b'abc')
    assert r.status_code == 502 and hc.deleted == ['22222222-2222-4222-8222-222222222222']


def test_an_iso_in_a_cdrom_is_not_deleted(client, media_hc):
    r = client.delete(f'/api/v1/media?cluster={CID}&kind=iso&uuid=11111111-1111-4111-8111-111111111111')
    assert r.status_code == 409 and 'web01' in r.get_json()['error'] and media_hc.deleted == []


class _ConvertingHC(_MediaHC):
    """HyperCore converting a qcow2: the upload answers 502 (its nginx gives up) while the image is listed as
    'uploading-<name>', then appears under its own name with a new uuid (seen on 9.8, 2026-11-22)."""
    def __init__(self, polls_until_done=2, answer=502, arrives=True):
        super().__init__()
        self.polls, self.answer, self.arrives, self.disks = polls_until_done, answer, arrives, []
    def _request(self, method, path, **kw):
        if path == '/VirtualDisk':
            if self.disks and self.disks[0]['name'].startswith('uploading-'):
                self.polls -= 1
                if self.polls <= 0:
                    self.disks = [{'uuid': 'new-uuid-after-convert', 'name': self.disks[0]['name'][len('uploading-'):], 'capacityBytes': 64 << 20}]
            return self.disks
        return super()._request(method, path, **kw)
    base = 'https://cluster/rest/v1'
    def http(self):
        hc = self
        class _S:
            def put(self, url, params=None, data=None, timeout=None, headers=None):
                data.read(-1)
                if hc.arrives:
                    hc.disks = [{'uuid': 'temp-uuid', 'name': 'uploading-' + params['filename'], 'capacityBytes': 1}]
                return types.SimpleNamespace(status_code=hc.answer, ok=hc.answer < 400, text='<html>502 Bad Gateway</html>', content=b'')
        return _S()


def test_a_disk_image_hypercore_converts_is_waited_for_and_gets_its_new_uuid(client, monkeypatch):
    hc = _ConvertingHC()
    monkeypatch.setattr(api.jobs, 'client_for', lambda cid: hc)
    monkeypatch.setattr('time.sleep', lambda s: None)
    r = client.put(f'/api/v1/media/upload?cluster={CID}&kind=disk&name=app.qcow2', data=b'q' * 100)
    assert r.status_code == 201 and r.get_json()['uuid'] == 'new-uuid-after-convert', r.get_json()


def test_a_502_with_no_image_on_the_cluster_is_a_failure(client, monkeypatch):
    hc = _ConvertingHC(arrives=False)
    monkeypatch.setattr(api.jobs, 'client_for', lambda cid: hc)
    monkeypatch.setattr('time.sleep', lambda s: None)
    r = client.put(f'/api/v1/media/upload?cluster={CID}&kind=disk&name=app.qcow2', data=b'q' * 100)
    assert r.status_code == 502


def test_a_long_conversion_answers_202(client, monkeypatch):
    hc = _ConvertingHC(polls_until_done=10 ** 6)
    monkeypatch.setattr(api.jobs, 'client_for', lambda cid: hc)
    monkeypatch.setattr('time.sleep', lambda s: None)
    monkeypatch.setattr(api, '_CONVERT_WAIT_SECONDS', -1)
    r = client.put(f'/api/v1/media/upload?cluster={CID}&kind=disk&name=app.qcow2', data=b'q' * 100)
    assert r.status_code == 202 and r.get_json()['converting'] is True
    listed = client.get(f'/api/v1/media?cluster={CID}').get_json()['disks']
    assert listed == [{'uuid': 'temp-uuid', 'name': 'app.qcow2', 'converting': True, 'size': 1}]


# ---------------------------------------------------------------------- interrupted uploads are void (1.9.2)
class _Stream:
    """A request body that breaks off after `n` bytes, the way a closed browser or a dropped connection does."""
    def __init__(self, data, n): self.data, self.n, self.pos = data, n, 0
    def tell(self): return self.pos
    def seek(self, *a): return self.pos
    def read(self, k=-1):
        if self.pos >= self.n:
            raise ConnectionResetError('the sender went away')
        out = self.data[self.pos:min(self.pos + (k if k > 0 else len(self.data)), self.n)]
        self.pos += len(out)
        return out


class _UploadDB:
    """backup.media_uploads in a list."""
    def __init__(self): self.rows, self.next = [], 1
    def _one(self, sql, args):
        row = {'id': self.next, 'cluster_id': args[0], 'kind': args[1], 'name': args[2], 'hc_uuid': None}
        self.rows.append(row); self.next += 1
        return {'id': row['id']}
    def _exec(self, sql, args):
        if sql.startswith('UPDATE'):
            next(r for r in self.rows if r['id'] == args[1])['hc_uuid'] = args[0]
        elif sql.startswith('DELETE'):
            self.rows = [r for r in self.rows if r['id'] != args[0]]
    def _all(self, sql, args=()): return list(self.rows)


def test_an_iso_upload_that_breaks_off_is_void_and_deleted(client, media_hc, monkeypatch):
    up = _UploadDB()
    for k in ('_one', '_exec', '_all'):
        monkeypatch.setattr(api.db, k, getattr(up, k), raising=False)
    r = client.put(f'/api/v1/media/upload?cluster={CID}&kind=iso&name=half.iso',
                   input_stream=_Stream(b'x' * 3000, 1000), environ_overrides={'CONTENT_LENGTH': '3000'})
    status = r.status_code
    assert status == 502, r.get_json()
    assert media_hc.deleted == ['22222222-2222-4222-8222-222222222222'], 'the half ISO is removed from the cluster'
    assert up.rows == [], 'and the upload is no longer recorded as in progress'


def test_uploads_left_by_an_earlier_run_are_voided_at_start(media_hc, monkeypatch):
    up = _UploadDB()
    up.rows = [{'id': 1, 'cluster_id': CID, 'kind': 'iso', 'name': 'half.iso', 'hc_uuid': '22222222-2222-4222-8222-222222222222'},
               {'id': 2, 'cluster_id': CID, 'kind': 'iso', 'name': 'have.iso', 'hc_uuid': '11111111-1111-4111-8111-111111111111'}]
    media_hc.isos.append({'uuid': '22222222-2222-4222-8222-222222222222', 'name': 'half.iso', 'readyForInsert': False, 'path': 'scribe/2'})
    for k in ('_one', '_exec', '_all'):
        monkeypatch.setattr(api.db, k, getattr(up, k), raising=False)
    monkeypatch.setattr(api, '_ACTIVE_UPLOADS', set())
    assert api.sweep_media_uploads() == 2
    assert media_hc.deleted == ['22222222-2222-4222-8222-222222222222'], 'the ready ISO (it did arrive) is kept'
    assert up.rows == []


# ------------------------------------------------------------------ vulnerability findings: decisions and notes
_AUTH = {'created_by': 'ann', 'author': 'ann', 'author_rank': 'node', 'author_node': FOLDER}


@pytest.fixture
def vclient(client, monkeypatch):
    saved = []
    finding = {'severity': 'high', 'kev': False, 'exploited': False}
    monkeypatch.setattr(api.db, 'finding_exists', lambda cid, vm, cve, product, raising=False: finding
                        if (vm, cve, product) == ('vm-1', 'CVE-2026-1', 'openssl') else None, raising=False)
    monkeypatch.setattr(api.db, 'add_decision', lambda d: saved.append(d) or dict(d, id=1), raising=False)
    monkeypatch.setattr(api.db, 'add_note', lambda n: saved.append(n) or dict(n, id=2), raising=False)
    client.saved = saved
    return client


def _mute(**kw):
    return {'kind': 'mute', 'cluster_id': CID, 'vm_uuid': 'vm-1', 'cve': 'CVE-2026-1', 'product': 'openssl',
            'reason': 'vendor', **_AUTH, **kw}


def test_a_mute_needs_a_reason_and_an_expiry_within_a_year(vclient):
    assert vclient.post('/api/v1/vulnscan/decisions', json=_mute(reason='because')).status_code == 400
    assert vclient.post('/api/v1/vulnscan/decisions', json=_mute(expires_days=366)).status_code == 400
    assert vclient.post('/api/v1/vulnscan/decisions', json=_mute(expires_days=0)).status_code == 400
    r = vclient.post('/api/v1/vulnscan/decisions', json=_mute())
    assert r.status_code == 201
    d = vclient.saved[-1]
    assert (d['scope'], d['vm_uuid'], d['severity_at'], d['kev_at']) == ('vm', 'vm-1', 'high', False)
    days = (d['expires_at'] - api.datetime.now(api.timezone.utc)).days
    assert 89 <= days <= 90, 'default 90 days'


def test_a_decision_needs_an_existing_finding_and_the_dashboards_author(vclient):
    assert vclient.post('/api/v1/vulnscan/decisions', json=_mute(cve='CVE-2026-2')).status_code == 404
    assert vclient.post('/api/v1/vulnscan/decisions', json=_mute(author_rank='god')).status_code == 400
    assert vclient.post('/api/v1/vulnscan/decisions', json=_mute(author_node=None)).status_code == 400
    assert vclient.post('/api/v1/vulnscan/decisions', json=_mute(cve="x' OR 1=1")).status_code == 400
    assert vclient.saved == []


def test_a_folder_mute_takes_the_clusters_own_folder(vclient):
    r = vclient.post('/api/v1/vulnscan/decisions', json=_mute(scope='folder', folder_id='ffffffff-0000-4000-8000-000000000009'))
    assert r.status_code == 201
    d = vclient.saved[-1]
    assert d['folder_id'] == FOLDER and 'vm_uuid' not in d


def test_an_acknowledgement_is_for_one_vm(vclient):
    ack = {'kind': 'ack', 'cluster_id': CID, 'vm_uuid': 'vm-1', 'cve': 'CVE-2026-1', 'product': 'openssl', **_AUTH}
    assert vclient.post('/api/v1/vulnscan/decisions', json=dict(ack, scope='cluster')).status_code == 400
    assert vclient.post('/api/v1/vulnscan/decisions', json=dict(ack, due_date='soon')).status_code == 400
    assert vclient.post('/api/v1/vulnscan/decisions', json=dict(ack, due_date='2027-01-31')).status_code == 201
    assert vclient.saved[-1]['due_date'] == api.date(2027, 1, 31) and 'expires_at' not in vclient.saved[-1]


def test_mitigation_checks_go_with_a_mitigated_mute_on_one_vm(vclient, monkeypatch):
    chk = [{'kind': 'service_disabled', 'name': 'Spooler'}]
    assert vclient.post('/api/v1/vulnscan/decisions', json=_mute(checks=chk)).status_code == 400, 'reason vendor'
    assert vclient.post('/api/v1/vulnscan/decisions', json=_mute(reason='mitigated', scope='cluster', checks=chk)).status_code == 400
    assert vclient.post('/api/v1/vulnscan/decisions', json=_mute(reason='mitigated', checks=[{'kind': 'regedit', 'name': 'x'}])).status_code == 400
    assert vclient.post('/api/v1/vulnscan/decisions', json=_mute(reason='mitigated', checks=chk * 6)).status_code == 400
    r = vclient.post('/api/v1/vulnscan/decisions', json=_mute(reason='mitigated', checks=[{'kind': 'service_disabled', 'name': ' Spooler ', 'x': 1}]))
    assert r.status_code == 201 and vclient.saved[-1]['checks'] == chk, 'normalized: trimmed, unknown keys dropped'


def test_a_tag_mute_names_one_of_the_vms_tags(vclient, monkeypatch):
    monkeypatch.setattr(api.db, 'vm_status_tags', lambda cid, vm: ['fortigate', 'dmz'], raising=False)
    assert vclient.post('/api/v1/vulnscan/decisions', json=_mute(scope='tag', tag='web')).status_code == 400
    assert vclient.post('/api/v1/vulnscan/decisions', json=_mute(scope='tag')).status_code == 400
    assert vclient.post('/api/v1/vulnscan/decisions', json=_mute(scope='tag', tag='fortigate')).status_code == 201
    d = vclient.saved[-1]
    assert (d['scope'], d['tag']) == ('tag', 'fortigate') and 'vm_uuid' not in d


def test_notes(vclient):
    note = {'cluster_id': CID, 'vm_uuid': 'vm-1', 'cve': 'CVE-2026-1', 'product': 'openssl', 'text': 'patch on Friday', **_AUTH}
    assert vclient.post('/api/v1/vulnscan/notes', json=dict(note, text='')).status_code == 400
    assert vclient.post('/api/v1/vulnscan/notes', json=dict(note, text='x' * 4001)).status_code == 400
    assert vclient.post('/api/v1/vulnscan/notes', json=dict(note, product='nginx')).status_code == 404
    assert vclient.post('/api/v1/vulnscan/notes', json=note).status_code == 201
    assert vclient.saved[-1]['author_rank'] == 'node'


# ----------------------------------------------------------------------------- unlock keys (relayed, write-only)
RP = '111111-222222-333333-444444-555555-666666-000000-121121'
KID = '4A3B9C1D-2E5F-4071-8899-AABBCCDDEEFF'


@pytest.fixture
def keys(client, monkeypatch):
    """Two proxy VMs with a key store, the built-in proxy (no store) and an old one; a fake proxy per id."""
    proxies = [{'id': 1, 'name': 'pk1', 'version': '0.8.0', 'capabilities': {'keystore': True}},
               {'id': 2, 'name': 'pk2', 'version': '0.8.0', 'capabilities': {'keystore': True}},
               {'id': 3, 'name': 'builtin', 'version': '0.8.0', 'capabilities': {'keystore': False}},
               {'id': 4, 'name': 'old', 'version': '0.7.1', 'capabilities': {}}]
    calls, audits, stores = [], [], {1: [], 2: []}

    class PC:
        def __init__(self, pid): self.pid = pid
        def _request(self, method, path, timeout=None, json=None, **kw):
            calls.append((self.pid, method, path, json))
            if method == 'GET':
                return stores[self.pid]
            if path == '/keys':
                if json['secret'] != RP:
                    raise api.ProxyError('proxy returned 400: not a BitLocker recovery password', {'error': 'not a BitLocker recovery password'})
                stores[self.pid].append({'id': 'a' * 31 + str(self.pid), 'kind': 'bitlocker', 'key_id': KID, 'hint': '…121121'})
                return {'result': 'added'}
            if path == '/keys/import':
                return {'dry_run': json['dry_run'], 'counts': {'imported': 1}, 'lines': [{'line': 2, 'ref': KID, 'result': 'imported'}]}
            return {'deleted': path.rsplit('/', 1)[-1]}
    api.db.get_proxies = lambda cid, enabled_only=False: proxies
    api.db.get_proxy = lambda pid, with_secret=False: {'id': pid}
    api.db.audit = lambda action, actor, detail, cid=None, target=None: audits.append((action, actor, detail, target))
    monkeypatch.setattr(api.incremental, 'ensure_reachable', lambda p: p)
    monkeypatch.setattr(api.incremental, 'proxy_client_for', lambda p: PC(p['id']))
    return types.SimpleNamespace(calls=calls, audits=audits, stores=stores)


def test_a_key_goes_to_every_proxy_with_a_key_store_and_is_never_returned_or_audited(client, keys):
    r = client.post('/api/v1/vulnscan/keys', json={'cluster_id': CID, 'kind': 'bitlocker', 'key_id': KID, 'secret': RP,
                                                   'updated_by': 'william'})
    assert r.status_code == 200 and r.get_json()['ok'] and RP not in r.get_data(as_text=True)
    assert sorted(c[0] for c in keys.calls) == [1, 2], 'not the built-in proxy, not one too old for a store'
    action, actor, detail, target = keys.audits[0]
    assert (action, actor, target) == ('vuln.key.add', 'william', f'vuln-key:{KID}') and RP not in repr(detail)
    listed = client.get(f'/api/v1/vulnscan/keys?cluster={CID}').get_json()
    assert len(listed['keys']) == 1 and listed['keys'][0]['missing_on'] == [] and len(listed['keys'][0]['held_by']) == 2
    assert {p['name']: p.get('reason') for p in listed['proxies'] if not p['keystore']} == {'builtin': 'builtin', 'old': 'version'}
    assert RP not in str(listed)


def test_an_invalid_key_is_refused_once_and_a_cluster_without_a_key_proxy_says_so(client, keys):
    r = client.post('/api/v1/vulnscan/keys', json={'cluster_id': CID, 'kind': 'bitlocker', 'key_id': KID, 'secret': '123'})
    assert r.status_code == 400 and 'recovery password' in r.get_json()['error'] and not keys.audits
    api.db.get_proxies = lambda cid, enabled_only=False: [{'id': 3, 'name': 'builtin', 'version': '0.8.0', 'capabilities': {'keystore': False}}]
    r = client.post('/api/v1/vulnscan/keys', json={'cluster_id': CID, 'kind': 'bitlocker', 'key_id': KID, 'secret': RP})
    assert r.status_code == 409 and 'built-in proxy' in r.get_json()['error']


def test_key_deletes_stay_on_the_clusters_own_proxies(client, keys):
    r = client.post('/api/v1/vulnscan/keys/delete', json={'cluster_id': CID, 'entries': [{'proxy_id': 3, 'id': 'a' * 32}]})
    assert r.status_code == 400 and not keys.calls, 'the built-in proxy (or another cluster\'s) is never asked'
    r = client.post('/api/v1/vulnscan/keys/delete', json={'cluster_id': CID, 'entries': [{'proxy_id': 1, 'id': '../x'}]})
    assert r.status_code == 400
    r = client.post('/api/v1/vulnscan/keys/delete', json={'cluster_id': CID, 'key_id': KID,
                                                          'entries': [{'proxy_id': 1, 'id': 'a' * 32}, {'proxy_id': 2, 'id': 'b' * 32}]})
    assert r.get_json()['ok'] and [c[2] for c in keys.calls] == [f"/keys/{'a' * 32}", f"/keys/{'b' * 32}"]
    assert keys.audits[-1][0] == 'vuln.key.delete'


def test_a_csv_dry_run_asks_one_proxy_and_an_import_all_with_the_clusters_vm_names(client, keys):
    r = client.post('/api/v1/vulnscan/keys/import', json={'cluster_id': CID, 'csv': f'ID,Password\n{KID},{RP}\n'})
    assert r.status_code == 200 and r.get_json()['dry_run'] and len(keys.calls) == 1 and not keys.audits
    assert keys.calls[0][3]['vm_names'] == {'dc01': 'vm-1', 'hcm-proxy': 'px'}
    r = client.post('/api/v1/vulnscan/keys/import', json={'cluster_id': CID, 'csv': f'ID,Password\n{KID},{RP}\n', 'dry_run': False})
    assert len(keys.calls) == 3 and keys.audits[-1][0] == 'vuln.key.import' and RP not in repr(keys.audits)
