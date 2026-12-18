"""dashboard/event_sources.py: what each state-based event source reports as open, with what keys, and that a source
it cannot see leaves its open events alone. The database and InfluxDB are faked; hcm_events itself is covered
against a real PostgreSQL in test_hcm_events_pg.py (integration)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import event_sources as src

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
C1 = '11111111-1111-1111-1111-111111111111'
C2 = '22222222-2222-2222-2222-222222222222'


class Ev:
    def __init__(self):
        self.calls = {}

    def reconcile(self, type_, prefix, now_open, resolve_title=None, resolve_data=None):
        for k in now_open:
            assert k.startswith(prefix), (k, prefix)
        self.calls.setdefault(type_, []).append({'prefix': prefix, 'open': now_open, 'resolve_title': resolve_title,
                                                 'resolve_data': resolve_data})
        return len(now_open), 0

    def keys(self, type_):
        return {k for c in self.calls.get(type_, []) for k in c['open']}


def _helpers(monkeypatch, tables: dict, alerts=None, backup=(200, {'vms': []})):
    """tables: {a word in the SQL: rows}; the first word found in a query picks its rows."""
    def rows(h, sql, params=()):
        for word, out in tables.items():
            if word in sql:
                return [dict(r) for r in out]
        return []
    monkeypatch.setattr(src, '_rows', rows)
    cl = [SimpleNamespace(cluster_id=C1, name='cl-a'), SimpleNamespace(cluster_id=C2, name='cl-b')]
    calls = []
    return SimpleNamespace(enabled_clusters=lambda: cl, alert_items=lambda cids: alerts or {},
                           backup_call=lambda m, p, b=None: (calls.append(b), backup)[1], calls=calls)


def _pub(fresh, repl=()):
    return SimpleNamespace(node_data=lambda cids: ({}, fresh), replication_rows=lambda cl: list(repl))


def test_an_unreachable_cluster_opens_and_its_nodes_and_conditions_are_left_alone(monkeypatch):
    h = _helpers(monkeypatch, {
        'registered_at': [{'cluster_id': C1, 'registered_at': NOW - timedelta(days=30)},
                          {'cluster_id': C2, 'registered_at': NOW - timedelta(days=30)}],
        'cluster_nodes': [{'cluster_id': C1, 'node_uuid': 'n2', 'peer_id': 2, 'lan_ip': '10.0.0.12',
                           'network_status': 'OFFLINE'}]},
        alerts={C1: {'conditions_ok': True, 'items': [
            {'kind': 'condition', 'key': 'condition:diskHealth:n1', 'severity': 'warning', 'description': 'Drive 3',
             'name': 'diskHealth', 'node_uuid': 'n1', 'muted_until': None, 'raw_severity': 'WARNING'},
            {'kind': 'condition', 'key': 'condition:fan:n1', 'severity': 'notice', 'name': 'fan', 'muted_until': 'x'},
            {'kind': 'notice', 'key': 'backup:x', 'severity': 'warning'}]}})
    ev = Ev()
    src.cluster_pass(ev, h, _pub({C1: NOW - timedelta(seconds=40), C2: NOW - timedelta(minutes=9)}), now=NOW)
    assert ev.keys('cluster.unreachable') == {f'cluster:{C2}:reach'}
    assert ev.keys('cluster.node_offline') == {f'node:{C1}:n2'}
    assert [c['prefix'] for c in ev.calls['cluster.node_offline']] == [f'node:{C1}:'], 'cl-b is not asked about'
    assert ev.keys('cluster.condition') == {f'{C1}:condition:diskHealth:n1'}, 'the alert_id; muted and notices left out'
    rd = ev.calls['cluster.condition'][0]['resolve_data']
    assert rd(f'{C1}:condition:fan:n1') == {'resolution': 'muted'} and rd('other') == {'resolution': 'cleared'}
    t = ev.calls['cluster.unreachable'][0]['resolve_title']({'title': 'Cluster cl-b does not answer'})
    assert t == 'Cluster cl-b answers again'


def test_a_new_cluster_is_not_unreachable_before_its_first_poll(monkeypatch):
    h = _helpers(monkeypatch, {'registered_at': [{'cluster_id': C1, 'registered_at': NOW - timedelta(minutes=3)},
                                                 {'cluster_id': C2, 'registered_at': NOW - timedelta(minutes=30)}]})
    ev = Ev()
    src.cluster_pass(ev, h, _pub({}), now=NOW)
    assert ev.keys('cluster.unreachable') == {f'cluster:{C2}:reach'}


def test_conditions_are_not_resolved_when_influx_did_not_answer_them(monkeypatch):
    h = _helpers(monkeypatch, {}, alerts={C1: {'conditions_ok': False, 'items': []}, C2: {'conditions_ok': True, 'items': []}})
    ev = Ev()
    src.cluster_pass(ev, h, _pub({C1: NOW, C2: NOW}), now=NOW)
    assert [c['prefix'] for c in ev.calls['cluster.condition']] == [f'{C2}:condition:']


def test_influx_down_stops_the_cluster_pass_before_it_resolves_anything(monkeypatch):
    h = _helpers(monkeypatch, {})

    def boom(cids):
        raise ConnectionError('influx')
    ev = Ev()
    with pytest.raises(ConnectionError):
        src.cluster_pass(ev, h, SimpleNamespace(node_data=boom), now=NOW)
    assert ev.calls == {}


def test_stalled_replication(monkeypatch):
    h = _helpers(monkeypatch, {})
    repl = [{'cluster_id': C1, 'vm_uuid': 'v1', 'vm_name': 'app01', 'replication_uuid': 'r1', 'stalled': True,
             'last_movement': '2026-12-18T10:00:00Z', 'last_replicated': None, 'target_cluster_id': None},
            {'cluster_id': C1, 'vm_uuid': 'v2', 'vm_name': 'db01', 'replication_uuid': 'r2', 'stalled': False}]
    ev = Ev()
    src.cluster_pass(ev, h, _pub({C1: NOW, C2: NOW}, repl), now=NOW)
    assert ev.keys('replication.stalled') == {f'repl:{C1}:v1'}


def test_backup_failed_late_verify_and_test(monkeypatch):
    h = _helpers(monkeypatch, {
        'backup.runs': [
            {'cluster_id': C1, 'vm_uuid': 'v1', 'vm_name': 'app01', 'id': 9, 'status': 'ERROR',
             'message': 'copy to smb://u:pw@nas/x failed', 'finished_at': NOW, 'policy_id': 3},
            {'cluster_id': C1, 'vm_uuid': 'v2', 'vm_name': 'db01', 'id': 8, 'status': 'COMPLETE', 'message': '',
             'finished_at': NOW, 'policy_id': 3}],
        'verify_alerts': [
            {'id': 1, 'kind': 'failed', 'cluster_id': C1, 'chain_id': 44, 'vm_uuid': 'v1', 'vm_name': 'app01',
             'detail': 'block 7', 'created_at': NOW},
            {'id': 2, 'kind': 'test_failed', 'cluster_id': C2, 'chain_id': None, 'vm_uuid': 'v9', 'vm_name': 'x',
             'detail': 'no boot', 'created_at': NOW}],
        'enabled AND retired_at': [{'cluster_id': C1, 'vm_uuid': 'v1', 'vm_name': 'app01'}]},
        backup=(200, {'vms': [{'cluster_id': C1, 'vm_uuid': 'v1', 'vm_name': 'app01', 'late': True,
                               'last_success': None, 'expected_by': 'x', 'policy': {'policy_id': 3}}]}))
    ev = Ev()
    src.backup_pass(ev, h)
    assert ev.keys('backup.failed') == {f'backup:{C1}:v1'}
    failed = ev.calls['backup.failed'][0]['open'][f'backup:{C1}:v1']
    assert 'pw' not in failed['detail'] and failed['data']['run_id'] == 9
    assert ev.keys('backup.late') == {f'backup-late:{C1}:v1'}
    assert h.calls == [{'vms': [{'cluster_id': C1, 'vm_uuid': 'v1', 'vm_name': 'app01'}]}]
    assert ev.keys('backup.verify_failed') == {f'verify:{C1}:44'}
    assert ev.keys('backup.test_restore_failed') == {f'testrestore:{C2}:v9'}


def test_late_is_left_alone_when_the_backup_service_does_not_answer(monkeypatch):
    h = _helpers(monkeypatch, {'backup.runs': [], 'enabled AND retired_at': [{'cluster_id': C1, 'vm_uuid': 'v1', 'vm_name': 'a'}]},
                 backup=(0, None))
    ev = Ev()
    src.backup_pass(ev, h)
    assert 'backup.late' not in ev.calls and 'backup.failed' in ev.calls


def _finding(vm, cve, sev, kev=False, muted=False, cvss=5.0):
    return {'cluster_id': C1, 'vm_uuid': vm, 'vm_name': vm.upper(), 'cve': cve, 'product': 'openssl', 'severity': sev,
            'cvss': cvss, 'epss': None, 'kev': kev, 'kb': None, 'fixed_in': '3.0.9', 'muted': muted}


def test_vulnerability_events(monkeypatch):
    h = _helpers(monkeypatch, {
        "end_reason = 'mitigation'": [{'id': 5, 'cluster_id': C1, 'vm_uuid': 'v1', 'scope': 'vm', 'cve': 'CVE-9',
                                       'product': 'openssl', 'ended_at': NOW}],
        'vuln.findings f': [_finding('v1', 'CVE-1', 'critical', kev=True), _finding('v1', 'CVE-2', 'critical', cvss=9.1),
                            _finding('v1', 'CVE-3', 'high'), _finding('v2', 'CVE-4', 'critical', kev=True, muted=True),
                            _finding('v2', 'CVE-5', 'high', muted=True)],
        "eol_status = 'eol'": [{'cluster_id': C1, 'vm_uuid': 'v3', 'vm_name': 'old',
                                'systems': [{'os': {'PRETTY_NAME': 'Ubuntu 20.04'}, 'eol': {'status': 'eol', 'eol': '2025-05-31'}},
                                            {'os': {'PRETTY_NAME': 'Fine'}, 'eol': {'status': 'supported'}}]}]})
    ev = Ev()
    src.vuln_pass(ev, h)
    assert ev.keys('vuln.kev_found') == {f'vuln:{C1}:v1:CVE-1:openssl'}
    rd = ev.calls['vuln.kev_found'][0]['resolve_data']
    assert rd(f'vuln:{C1}:v2:CVE-4:openssl') == {'resolution': 'muted'}, 'muted: resolved as muted, reopens on unmute'
    assert rd(f'vuln:{C1}:v1:CVE-0:openssl') == {'resolution': 'fixed'}
    crit = ev.calls['vuln.critical_open'][0]['open']
    assert set(crit) == {f'vuln-crit:{C1}:v1'}, 'v2 has only muted findings'
    assert crit[f'vuln-crit:{C1}:v1']['data'] == {'critical': 2, 'top': [{'cve': 'CVE-1', 'product': 'openssl'},
                                                                        {'cve': 'CVE-2', 'product': 'openssl'}]}
    assert ev.keys('vuln.high_open') == {f'vuln-high:{C1}:v1'}
    assert ev.calls['vuln.high_open'][0]['open'][f'vuln-high:{C1}:v1']['severity'] == 'notice'
    assert ev.keys('vuln.out_of_support') == {f'eos:{C1}:v3:Ubuntu 20.04'}
    assert ev.keys('vuln.mitigation_failed') == {f'mitig:{C1}:v1:CVE-9'}


def test_capacity_events_only_for_warnings_within_180_days(monkeypatch):
    def r(node, res, days, sev):
        return {'cluster_id': C1, 'node_uuid': node, 'resource': res, 'days_until_exhaustion': days,
                'exhaustion_date': NOW + timedelta(days=days or 0), 'severity': sev}
    h = _helpers(monkeypatch, {'resource_exhaustion': [r(None, 'storage_capacity', 74, 'WARNING'),
                                                       r('n1', 'ram', 20, 'EMERGENCY'), r('n2', 'cpu', 300, 'WARNING'),
                                                       r('n3', 'cpu', 10, 'INFO'), r('n4', 'network', None, 'CRITICAL')]})
    ev = Ev()
    src.capacity_pass(ev, h)
    got = ev.calls['capacity.exhaustion'][0]['open']
    assert set(got) == {f'cap:{C1}:-:storage_capacity', f'cap:{C1}:n1:ram'}
    assert got[f'cap:{C1}:n1:ram']['severity'] == 'critical'


def test_the_lifecycle_runs_events_only_while_the_api_is_on(monkeypatch):
    import api_lifecycle
    monkeypatch.setattr(api_lifecycle.db, 'settings', lambda: {'enabled': False})
    monkeypatch.setitem(api_lifecycle._helpers, 'h', object())
    monkeypatch.setitem(api_lifecycle._helpers, 'pub', object())
    assert len(api_lifecycle._steps(True)) == 3, 'off: retention only'
    monkeypatch.setattr(api_lifecycle.db, 'settings', lambda: {'enabled': True, 'enabled_at': NOW})
    assert len(api_lifecycle._steps(False)) == 7
    assert len(api_lifecycle._steps(True)) == 9


def test_idle_days_count_from_when_the_api_was_switched_on():
    import api_tokens
    c = {'enabled': True, 'expires_at': NOW + timedelta(days=300), 'token_issued_at': NOW - timedelta(days=200),
         'last_used_at': NOW - timedelta(days=150), 'warned_unused_at': None, 'warned_expiry_at': None}
    assert api_tokens.lifecycle_actions(c, NOW) == ['disable']
    assert api_tokens.lifecycle_actions(c, NOW, api_on_since=NOW - timedelta(days=2)) == []
    assert api_tokens.lifecycle_actions(c, NOW, api_on_since=NOW - timedelta(days=20)) == ['warn_unused']
