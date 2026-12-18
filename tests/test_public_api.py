"""The public API (plans/PLAN-public-api.md, plans/SPEC-public-api-v1.md): tokens, the lifecycle rules, the gate
in front of /public-api/v1 (switch, token, address, rate limit, cookie never accepted), the shaping of answers,
and the Prometheus writer. The data layer is faked; the SQL is checked against a real PostgreSQL by hand (no live-stack test yet)."""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import api_tokens
import public_data
import rbac

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
C1 = '11111111-1111-1111-1111-111111111111'
C2 = '22222222-2222-2222-2222-222222222222'
F_A = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
F_B = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'


# ── tokens ─────────────────────────────────────────────────────────────────────────────────────────────
def test_a_new_token_parses_and_matches_only_itself():
    key_id, token, h = api_tokens.new_token()
    assert token.startswith(f'hcm_{key_id}_') and len(key_id) == 12
    assert api_tokens.parse_bearer(f'Bearer {token}') == (key_id, token)
    assert api_tokens.parse_bearer(f'bearer   {token}  ') == (key_id, token)
    assert api_tokens.token_matches(token, h)
    other = api_tokens.new_token()[1]
    assert not api_tokens.token_matches(other, h)
    assert not api_tokens.token_matches(token, None)
    assert h != token and len(h) == 64, 'only the SHA-256 is stored'


@pytest.mark.parametrize('header', [None, '', 'Basic dXNlcjpwYXNz', 'Bearer', 'Bearer hcm_short_x',
                                    'Bearer hcm_ABCDEF123456_' + 'a' * 43, 'Token hcm_0123456789ab_' + 'a' * 43])
def test_anything_else_is_not_a_token(header):
    assert api_tokens.parse_bearer(header) is None


def test_expiry_default_bounds_and_best_practice():
    assert api_tokens.expiry_days(None) == 365 and api_tokens.expiry_days('') == 365
    assert api_tokens.expiry_days('3650') == 3650
    for bad in ('0', '-1', '3651', 'x', 1.5e9):
        with pytest.raises(ValueError):
            api_tokens.expiry_days(bad)
    assert not api_tokens.outside_best_practice(730) and api_tokens.outside_best_practice(731)


def _client(**kw):
    c = {'enabled': True, 'expires_at': NOW + timedelta(days=200), 'token_issued_at': NOW - timedelta(days=30),
         'last_used_at': NOW - timedelta(hours=1), 'warned_unused_at': None, 'warned_expiry_at': None}
    c.update(kw)
    return c


def test_lifecycle_rules():
    assert api_tokens.lifecycle_actions(_client(), NOW) == []
    assert api_tokens.lifecycle_actions(_client(enabled=False, expires_at=NOW - timedelta(days=1)), NOW) == []
    assert api_tokens.lifecycle_actions(_client(expires_at=NOW - timedelta(seconds=1)), NOW) == ['expire']
    assert api_tokens.lifecycle_actions(_client(last_used_at=NOW - timedelta(days=15)), NOW) == ['warn_unused']
    # warned already since the last call: not again
    assert api_tokens.lifecycle_actions(_client(last_used_at=NOW - timedelta(days=20),
                                                warned_unused_at=NOW - timedelta(days=5)), NOW) == []
    assert api_tokens.lifecycle_actions(_client(last_used_at=NOW - timedelta(days=90), token_issued_at=NOW - timedelta(days=200)), NOW) == ['disable']
    # a new token restarts the count: used 90 days ago, but reissued 30 days ago
    assert api_tokens.lifecycle_actions(_client(last_used_at=NOW - timedelta(days=90)), NOW) == ['warn_unused']
    # never used: counted from when the token was issued
    assert api_tokens.lifecycle_actions(_client(last_used_at=None, token_issued_at=NOW - timedelta(days=91)), NOW) == ['disable']
    assert api_tokens.lifecycle_actions(_client(expires_at=NOW + timedelta(days=10)), NOW) == ['warn_expiry']
    assert api_tokens.lifecycle_actions(_client(expires_at=NOW + timedelta(days=10), warned_expiry_at=NOW - timedelta(days=1)), NOW) == []


def test_heavy_use_needs_three_different_hours_in_a_week():
    h = lambda d, hr: NOW - timedelta(days=d, hours=hr)    # noqa: E731
    assert not api_tokens.heavy_use([(h(0, 1), 500), (h(1, 1), 500)], None, NOW)
    assert api_tokens.heavy_use([(h(0, 1), 500), (h(1, 1), 451), (h(2, 3), 600)], None, NOW)
    assert not api_tokens.heavy_use([(h(0, 1), 500), (h(1, 1), 450), (h(8, 3), 600)], None, NOW), '450 is not over, 8 days is too old'
    # an approved level of 500 stops it until 25 % above: 625
    assert not api_tokens.heavy_use([(h(0, 1), 600), (h(1, 1), 600), (h(2, 1), 600)], 500, NOW)
    assert api_tokens.flag_level(500) == 625 and api_tokens.flag_level(100) == 450


def test_allowlist():
    assert api_tokens.parse_allowlist('10.0.0.0/24, 192.0.2.10\n2001:db8::/32') == ['10.0.0.0/24', '192.0.2.10/32', '2001:db8::/32']
    assert api_tokens.parse_allowlist('') == [] and api_tokens.parse_allowlist(None) == []
    with pytest.raises(ValueError):
        api_tokens.parse_allowlist('10.0.0.0/33')
    allow = ['10.0.0.0/24', '2001:db8::/32']
    assert api_tokens.ip_allowed('10.0.0.7', allow) and api_tokens.ip_allowed('2001:db8::1', allow)
    assert not api_tokens.ip_allowed('10.0.1.7', allow) and not api_tokens.ip_allowed('garbage', allow)
    assert api_tokens.ip_allowed('203.0.113.9', [])


def test_an_api_client_role_is_read_only():
    import api_clients_db as db
    assert db.role_is_readonly({'builtin_key': 'api_reader', 'permissions': []})
    assert db.role_is_readonly({'builtin_key': 'viewer', 'permissions': []})
    assert not db.role_is_readonly({'builtin_key': 'engineer', 'permissions': []})
    assert not db.role_is_readonly({'builtin_key': None, 'permissions': ['vm.view', 'vm.power']})
    assert not db.role_is_readonly({'builtin_key': None, 'permissions': ['vuln.notes.read']}), 'notes are never in the API'
    assert rbac.BUILTIN_ROLES['api_reader']['perms'] == rbac.API_READABLE


def test_a_clients_rights_are_its_role_at_its_place_and_never_more():
    import api_clients_db as db
    tree = rbac.Tree(parent={F_A: None, F_B: None}, level={F_A: 'customer', F_B: 'customer'},
                     cluster_folder={C1: F_A, C2: F_B})
    # a custom role that somehow holds a write permission: the client still only reads
    c = {'scope_kind': 'node', 'node_id': F_A, 'cluster_id': None, 'builtin_key': None,
         'role_permissions': ['vm.view', 'vm.power', 'backup.view']}
    a = db.client_access(c, tree)
    assert a.can('vm.view', C1) and a.can('backup.view', C1)
    assert not a.can('vm.power', C1), 'v1 is read-only whatever the role says'
    assert not a.can('vm.view', C2), 'another customer is out of reach'


# ── data shaping ───────────────────────────────────────────────────────────────────────────────────────
def _rec(t, **v):
    return (t, v)


def test_newest_keeps_the_newest_value_per_field_and_the_newest_tags():
    t0, t1 = NOW - timedelta(minutes=2), NOW - timedelta(minutes=1)
    recs = [_rec(t1, cluster_id=C1, vm_uuid='v1', vm_state='RUNNING', node_uuid='n2', _field='num_vcpu', _value=4),
            _rec(t0, cluster_id=C1, vm_uuid='v1', vm_state='STOPPED', node_uuid='n1', _field='num_vcpu', _value=2),
            _rec(t0, cluster_id=C1, vm_uuid='v1', vm_state='STOPPED', node_uuid='n1', _field='mem_bytes', _value=1024)]
    out = public_data.newest(recs, lambda v: (v['cluster_id'], v['vm_uuid']))
    row = out[(C1, 'v1')]
    assert row['num_vcpu'] == 4 and row['mem_bytes'] == 1024 and row['tags']['node_uuid'] == 'n2'


def test_vm_rows_join_inventory_cpu_disks_and_the_index():
    t = NOW - timedelta(minutes=1)
    inv = [_rec(t, cluster_id=C1, vm_uuid='v1', vm_name='app01', vm_state='RUNNING', vm_os='os_windows', node_uuid='n1',
                vm_tag='web', _field=f, _value=v) for f, v in (('num_vcpu', 4), ('mem_bytes', 8 << 30), ('snapshot_count', 2))]
    cpu = [_rec(t, cluster_id=C1, vm_uuid='v1', _field='cpu_usage', _value=12.5)]
    vsd = [_rec(t, cluster_id=C1, vm_uuid='v1', vsd_uuid='d1', vsd_name='C', vsd_type='VIRTIO_DISK', _field='read_iops', _value=40),
           _rec(t, cluster_id=C1, vm_uuid='v1', vsd_uuid='d1', vsd_name='C', vsd_type='VIRTIO_DISK', _field='write_iops', _value=95.5),
           _rec(t, cluster_id=C1, vm_uuid='v1', vsd_uuid='d2', vsd_name='cd', vsd_type='IDE_CDROM', _field='read_iops', _value=0)]
    disk = [_rec(t, cluster_id=C1, vsd_uuid='d1', _field='capacity_bytes', _value=100 << 30),
            _rec(t, cluster_id=C1, vsd_uuid='d1', _field='allocation_bytes', _value=60 << 30)]
    index = {C1: [{'uuid': 'v1', 'name': 'app01', 'tags': ['web', 'prod'], 'description': 'Front end', 'machine': 'uefi',
                   'nics': [{'mac': '7C:4C:58:00:00:01', 'vlan': 20, 'ipv4': ['10.20.0.15']}]}]}
    [v] = public_data.vms(inv, cpu, vsd, disk, index)
    assert v['state'] == 'running' and v['vcpu'] == 4 and v['memory_bytes'] == 8 << 30
    assert v['tags'] == ['web', 'prod'] and v['description'] == 'Front end'
    assert v['current'] == {'cpu_ratio': 0.125, 'read_iops': 40.0, 'write_iops': 95.5}
    assert v['disks'] == [{'name': 'C', 'type': 'VIRTIO_DISK', 'capacity_bytes': 100 << 30, 'allocated_bytes': 60 << 30}], 'no CD-ROM'
    assert v['nics'] == [{'mac': '7C:4C:58:00:00:01', 'vlan': 20, 'ipv4': ['10.20.0.15']}]


def test_nodes_mark_maintenance_and_witness_apart():
    t = NOW
    recs = [_rec(t, cluster_id=C1, node_uuid='n1', _field='cpu_usage', _value=31)]
    rows = [{'cluster_id': C1, 'node_uuid': 'n1', 'peer_id': 1, 'lan_ip': '10.0.0.11', 'network_status': 'ONLINE', 'disposition': 'IN',
             'allow_running_vms': True, 'virtualization_online': True, 'supports_virtualization': True},
            {'cluster_id': C1, 'node_uuid': 'n2', 'peer_id': 2, 'network_status': 'ONLINE', 'disposition': 'IN',
             'allow_running_vms': False, 'virtualization_online': True, 'supports_virtualization': True},
            {'cluster_id': C1, 'node_uuid': 'w', 'peer_id': 3, 'network_status': 'ONLINE', 'disposition': 'IN',
             'allow_running_vms': False, 'virtualization_online': False, 'supports_virtualization': False},
            {'cluster_id': C1, 'node_uuid': 'gone', 'present': False}]
    ns = public_data.nodes(recs, rows)[C1]
    assert [n['node_uuid'] for n in ns] == ['n1', 'n2', 'w']
    assert ns[0]['cpu_ratio'] == 0.31 and not ns[0]['maintenance']
    assert ns[1]['maintenance'] and not ns[1]['witness']
    assert ns[2]['witness'] and not ns[2]['maintenance'], 'a witness also has allowRunningVMs=false'


def test_answers_name_no_person_and_hide_share_credentials():
    import public_api as pa
    a = pa.public_alert(C1, {'key': 'condition:diskHealth:n1', 'kind': 'condition', 'name': 'diskHealth', 'severity': 'warning',
                             'description': 'Drive 3', 'node_uuid': 'n1', 'since': '2026-12-17T22:41:00+00:00',
                             'muted_until': None, 'muted_by': 'alice@example.com'})
    assert a['alert_id'] == f'{C1}:condition:diskHealth:n1' and a['source'] == 'hypercore' and 'muted_by' not in a
    assert pa._clean_message('copy to smb://svc:S3cret@nas/share failed') == 'copy to smb://***@nas/share failed'
    assert pa._clean_message('CIFS://backupsvc@nas/share refused') == 'CIFS://***@nas/share refused'
    assert pa._clean_message('smb://nas/share full') == 'smb://nas/share full'
    ev = pa.public_event({'id': 0x4b21, 'at': NOW, 'type': 'backup.failed', 'state': 'open', 'severity': 'critical',
                          'dedup_key': 'backup:x', 'cluster_id': C1, 'title': 'Backup failed', 'link': '/',
                          'data': '{"run_id": 5}'}, 'https://hcm.example/')
    assert ev['event_id'] == 'evt_0000000000004b21' and ev['link'] == 'https://hcm.example/' and ev['data'] == {'run_id': 5}
    assert pa.public_event({'id': 1, 'at': NOW, 'type': 't', 'state': 'none', 'severity': 'info', 'title': 'x', 'link': '/'},
                           None)['link'] is None, 'no address in links set: no link'


def test_cursors_round_trip_and_reject_garbage():
    import public_api as pa
    c = pa.encode_cursor({'id': 42})
    assert pa.decode_cursor(c) == {'id': 42} and '=' not in c
    with pytest.raises(pa.Problem):
        pa.decode_cursor('not-a-cursor!')


def test_prometheus_families_are_written_together():
    import public_api as pa
    lines = []
    m = pa.MetricWriter(lines)
    m.family('hcm_a', 'gauge', 'A.')
    m.family('hcm_b', 'gauge', 'B.')
    m.sample('hcm_a', 1, {'vm': 'x'})
    m.sample('hcm_b', 2, {'vm': 'say "hi"\n'})
    m.sample('hcm_a', None, {'vm': 'skipped'})
    m.sample('hcm_a', True, {})
    m.render()
    assert lines == ['# HELP hcm_a A.', '# TYPE hcm_a gauge', 'hcm_a{vm="x"} 1', 'hcm_a 1',
                     '# HELP hcm_b B.', '# TYPE hcm_b gauge', 'hcm_b{vm="say \\"hi\\"\\n"} 2']


# ── the gate ───────────────────────────────────────────────────────────────────────────────────────────
class _Cur:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def execute(self, *_a, **_k):
        pass

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return {'lo': None, 'hi': 0, 'n': 0}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Conn:
    def cursor(self):
        return _Cur()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture
def api(dash, monkeypatch):
    import access_db
    import api_clients_db as db
    import public_api as pa
    import user_db
    key_id, token, h = api_tokens.new_token()
    state = SimpleNamespace(enabled=True, minute=1, calls=[], failures=[], token=token, ip_allow=[], kind='node',
                            node=F_A, perms=None)

    def row(k):
        if k != key_id:
            return None
        return {'client_id': 'c0000000-0000-0000-0000-000000000000', 'key_id': key_id, 'token_hash': h, 'name': 'SOC A',
                'enabled': True, 'expires_at': NOW + timedelta(days=3650), 'ip_allowlist': state.ip_allow,
                'scope_kind': state.kind, 'node_id': state.node if state.kind == 'node' else None, 'cluster_id': None,
                'builtin_key': 'api_reader', 'role_permissions': [], 'log_calls': False, 'last_used_at': None,
                'last_used_ip': None, 'vuln_events_from': 'critical'}
    monkeypatch.setattr(db, 'api_enabled', lambda: state.enabled)
    monkeypatch.setattr(db, 'by_key', row)
    monkeypatch.setattr(db, 'count_call', lambda cid: state.minute)
    monkeypatch.setattr(db, 'record_call', lambda cid, **kw: state.calls.append(kw))
    monkeypatch.setattr(user_db, 'record_login_failure', lambda login, ip, step: state.failures.append((login, step)))
    tree = rbac.Tree(parent={F_A: None, F_B: None}, level={F_A: 'customer', F_B: 'customer'},
                     name={F_A: 'Customer A', F_B: 'Customer B'}, cluster_folder={C1: F_A, C2: F_B})
    monkeypatch.setattr(access_db, 'load_tree', lambda: tree)
    clusters = [SimpleNamespace(cluster_id=C1, name='cl-a', folder_id=F_A, hc_version='9.4', hc_cluster_uuid=None, uses_v2=True),
                SimpleNamespace(cluster_id=C2, name='cl-b', folder_id=F_B, hc_version='9.4', hc_cluster_uuid=None, uses_v2=True)]
    monkeypatch.setattr(dash, '_enabled_clusters', lambda: clusters)
    monkeypatch.setattr(dash, '_influx_records', lambda flux: [])
    monkeypatch.setattr(dash, '_pg', lambda: _Conn())
    monkeypatch.setattr(dash, '_module_flags', lambda: {'backup': False, 'vulnerabilities': False, 'foresight': False})
    monkeypatch.setattr(dash, '_alert_items', lambda cids: {c: {'items': [], 'counts': {'critical': 0, 'warning': 0, 'notice': 0, 'info': 0}} for c in cids})
    monkeypatch.setattr(dash, '_vm_index_rows', lambda cid: [])
    monkeypatch.setattr(dash, '_cluster_stats_all', lambda: {})
    monkeypatch.setattr(dash, '_backup_json', lambda m, p, b=None, timeout=20: (0, None))
    monkeypatch.setattr(dash, '_client_ip', lambda: '198.51.100.7')
    monkeypatch.setattr(pa, '_now', lambda: NOW) if hasattr(pa, '_now') else None
    dash._public.metrics_cache.clear()      # one app for all tests: no answer of another test
    state.client = dash.app.test_client()
    state.auth = {'Authorization': f'Bearer {token}'}
    return state


def test_switched_off_the_whole_api_is_404_problem_json(api):
    api.enabled = False
    r = api.client.get('/public-api/v1/status', headers=api.auth)
    assert r.status_code == 404 and r.mimetype == 'application/problem+json'
    assert r.get_json()['type'] == 'about:blank'
    assert api.client.get('/public-api/v1/openapi.json').status_code == 404


def test_without_a_valid_token_401_and_only_a_wrong_token_counts_for_the_address(api):
    r = api.client.get('/public-api/v1/status')
    assert r.status_code == 401 and r.headers['WWW-Authenticate'] == 'Bearer'
    body = r.get_json()
    assert body['title'] == 'Unauthorized' and body['status'] == 401 and body['instance'] == '/public-api/v1/status'
    r2 = api.client.get('/public-api/v1/status', headers={'Authorization': 'Bearer hcm_0123456789ab_' + 'x' * 43})
    assert r2.status_code == 401
    assert api.failures == [('api:0123456789ab', 'api_token')], \
        'a request without a token is not counted: behind a proxy it would block everyone'
    assert api.calls == [], 'an unknown token is not a client: nothing counted for one'


def test_a_blocked_address_refuses_wrong_tokens_but_never_a_valid_one(api, monkeypatch):
    import public_api
    monkeypatch.setattr(public_api.db, 'token_failures_from', lambda ip: public_api.TOKEN_FAILURES_PER_IP)
    r = api.client.get('/public-api/v1/status', headers={'Authorization': 'Bearer hcm_0123456789ab_' + 'x' * 43})
    assert r.status_code == 429 and r.headers['Retry-After'] == '900'
    assert api.failures == [], 'a refused wrong token is not counted again'
    assert api.client.get('/public-api/v1/status', headers=api.auth).status_code == 200


def test_a_valid_token_reads_status_with_the_contract_headers(api):
    r = api.client.get('/public-api/v1/status', headers=api.auth)
    assert r.status_code == 200, r.data
    d = r.get_json()
    assert d['api_version'] == '1.0.0' and d['client']['name'] == 'SOC A'
    assert [c['cluster_id'] for c in d['clusters']] == [C1], 'only the client\'s own customer'
    assert d['clusters'][0]['reachable'] is False, 'no data: not reachable'
    assert r.headers['Cache-Control'] == 'no-store' and r.headers['HCM-API-Version'] == '1.0.0'
    assert r.headers['RateLimit-Limit'] == '600' and r.headers['RateLimit-Remaining'] == '599'
    assert 'Set-Cookie' not in r.headers
    assert len(api.calls) == 1 and api.calls[0]['status'] == 200 and api.calls[0]['path'] == '/public-api/v1/status'


def test_the_session_cookie_is_never_a_login_on_the_public_api(api, dash):
    with api.client.session_transaction() as s:
        s['user_id'], s['username'] = 'u1', 'admin@example.com'
    r = api.client.get('/public-api/v1/status')
    assert r.status_code == 401, 'a signed-in browser without a token gets nothing'


def test_a_token_is_never_a_login_on_the_dashboards_api(api):
    assert api.client.get('/api/users/me', headers=api.auth).status_code == 401


def test_rate_limit_answers_429_with_retry_after(api):
    api.minute = 601
    r = api.client.get('/public-api/v1/status', headers=api.auth)
    assert r.status_code == 429 and 1 <= int(r.headers['Retry-After']) <= 60
    assert r.headers['RateLimit-Remaining'] == '0'
    assert api.calls[-1]['status'] == 429, 'a refused call is counted too'


def test_an_address_outside_the_allowlist_is_403(api):
    api.ip_allow = ['10.0.0.0/8']
    r = api.client.get('/public-api/v1/status', headers=api.auth)
    assert r.status_code == 403 and r.get_json()['title'] == 'Address not allowed'


def test_v1_only_reads(api):
    r = api.client.post('/public-api/v1/status', headers=api.auth)
    assert r.status_code in (403, 405), 'refused before anything runs'
    r = api.client.delete('/public-api/v1/clusters', headers=api.auth)
    assert r.status_code == 405 and r.headers['Allow'] == 'GET, HEAD'


def test_another_customers_cluster_does_not_exist(api):
    assert api.client.get(f'/public-api/v1/clusters/{C2}', headers=api.auth).status_code == 404
    assert api.client.get(f'/public-api/v1/clusters/{C2}/nodes', headers=api.auth).status_code == 404
    assert api.client.get('/public-api/v1/clusters/not-a-uuid', headers=api.auth).status_code == 404
    r = api.client.get(f'/public-api/v1/clusters?cluster={C2}', headers=api.auth)
    assert r.status_code == 200 and r.get_json()['items'] == [], 'a filter outside the reach matches nothing'
    r = api.client.get('/public-api/v1/clusters?cluster=nope', headers=api.auth)
    assert r.status_code == 400 and 'UUID' in r.get_json()['detail']


def test_unknown_paths_and_bad_filters_answer_problems(api):
    r = api.client.get('/public-api/v1/nothing-here', headers=api.auth)
    assert r.status_code == 404 and r.mimetype == 'application/problem+json'
    r = api.client.get('/public-api/v1/alerts?severity=urgent', headers=api.auth)
    assert r.status_code == 400 and 'urgent' in r.get_json()['detail']
    r = api.client.get('/public-api/v1/clusters?limit=5000', headers=api.auth)
    assert r.status_code == 400


def test_the_spec_is_readable_without_a_token(api, repo):
    r = api.client.get('/public-api/v1/openapi.json')
    assert r.status_code == 200
    assert r.get_json()['openapi'].startswith('3.1')


def test_cluster_list_pages_with_a_cursor(api):
    api.kind = 'root'
    r = api.client.get('/public-api/v1/clusters?limit=1', headers=api.auth)
    d = r.get_json()
    assert r.status_code == 200 and [c['name'] for c in d['items']] == ['cl-a'] and d['next_cursor']
    d2 = api.client.get(f"/public-api/v1/clusters?limit=1&cursor={d['next_cursor']}", headers=api.auth).get_json()
    assert [c['name'] for c in d2['items']] == ['cl-b'] and d2['next_cursor'] is None
    assert d['items'][0]['state'] == 'unreachable'


def test_events_hide_install_wide_events_from_a_client_below_the_root(api, dash, monkeypatch):
    seen = []

    class Cur(_Cur):
        def execute(self, sql, params=()):
            seen.append((sql, params))

    class Conn(_Conn):
        def cursor(self):
            return Cur()
    monkeypatch.setattr(dash, '_pg', lambda: Conn())
    r = api.client.get('/public-api/v1/events', headers=api.auth)
    assert r.status_code == 200
    q = next(s for s, _ in seen if 'FROM events.log e' in s)
    assert 'OR e.cluster_id IS NULL' not in q and "e.type <> 'vuln.high_open'" in q
    api.kind = 'root'
    seen.clear()
    api.client.get('/public-api/v1/events?type=backup.*&severity=critical', headers=api.auth)
    q, params = next((s, p) for s, p in seen if 'FROM events.log e' in s)
    assert 'OR e.cluster_id IS NULL' in q and 'backup.%' in params
    assert api.client.get('/public-api/v1/events?type=DROP%20TABLE', headers=api.auth).status_code == 400


# ── /metrics: InfluxDB load (1.13.1) ──────────────────────────────────────────────────────────────────
def test_metrics_asks_influx_each_thing_once_pushed_down_and_reuses_the_answer(api, dash, monkeypatch):
    """1.13.0 took 51 s on an MSP installation: contains() kept every query out of InfluxDB's storage engine, the
    VM lookup ran twice per scrape, and scrapes that outlasted Prometheus' timeout piled up."""
    queries = []
    monkeypatch.setattr(dash, '_influx_records', lambda flux: queries.append(flux) or [])
    r = api.client.get('/public-api/v1/metrics', headers=api.auth)
    assert r.status_code == 200 and 'hcm_scrape_duration_seconds' in r.get_data(as_text=True)
    assert queries, 'the build asks InfluxDB'
    assert len(queries) == len(set(queries)), 'no query twice within one scrape'
    assert not [q for q in queries if 'contains(' in q], 'cluster filters InfluxDB can push down'
    n = len(queries)
    assert api.client.get('/public-api/v1/metrics', headers=api.auth).get_data() == r.get_data()
    assert len(queries) == n, 'a second scrape within the cache time builds nothing'


def test_flux_in_is_a_regex_for_ids_and_contains_otherwise():
    assert public_data.flux_in('cluster_id', ['a1-b2', 'c3', 'a1-b2']) == 'r["cluster_id"] =~ /^(a1-b2|c3)$/'
    assert public_data.flux_in('cluster_id', []) == 'false'
    assert public_data.flux_in('x', ['a/b']) == 'contains(value: r["x"], set: ["a/b"])', 'never a regex it could break'
    q = public_data.flux_latest('metrics', 'vm_metrics', ('cpu_usage',), [C1, C2])
    assert q.count('|> filter(') == 1 and '|> last()' in q and 'contains(' not in q
