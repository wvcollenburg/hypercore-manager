"""backup/vulnmatch.py — which VMs are matched when, and that an incomplete match never closes findings."""
import importlib
import os
import sys
import types
from datetime import datetime, timedelta, timezone

import pytest

_BACKUP = os.path.join(os.path.dirname(__file__), '..', 'backup')
_CLASH = ('config', 'db', 'log', 'api', 'hypercore', 'jobs', 'scheduler', 'incremental', 'vulnscan', 'vulnmatch',
          'proxy_client', 'manifest_names')


def _import():
    saved = {n: sys.modules.pop(n) for n in _CLASH if n in sys.modules}
    sys.path.insert(0, _BACKUP)
    try:
        return importlib.import_module('vulnmatch')
    finally:
        sys.path.remove(_BACKUP)
        for n in _CLASH:
            sys.modules.pop(n, None)
        sys.modules.update(saved)


vm = _import()
NOW = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)


def _row(name, inv, matched_inv, matched_ago=None, data=None):
    return {'cluster_id': 'c', 'vm_uuid': name, 'vm_name': name, 'inventory_id': inv, 'matched_inventory': matched_inv,
            'matched_at': NOW - matched_ago if matched_ago else None, 'data_version': data, 'error': None}


def test_due():
    rows = [_row('never', 1, None), _row('newer', 3, 2, timedelta(hours=1), 100), _row('fresh', 4, 4, timedelta(hours=1), 100),
            _row('old-data', 5, 5, timedelta(hours=30), 100), _row('recent-old-data', 6, 6, timedelta(hours=2), 100),
            _row('current', 7, 7, timedelta(hours=30), 200)]
    got = [r['vm_uuid'] for r in vm.due(rows, 200, NOW)]
    assert got == ['never', 'newer', 'old-data'], 'new inventories first; newer data only after REMATCH_AFTER'
    assert [r['vm_uuid'] for r in vm.due(rows, None, NOW)] == ['never', 'newer']
    rows[4]['error'] = 'Windows not matched: the MSRC data has not been downloaded yet'
    assert 'recent-old-data' in [r['vm_uuid'] for r in vm.due(rows, 200, NOW)], 'incomplete: again as soon as data is newer'


@pytest.fixture
def fake(monkeypatch):
    calls = []
    fdb = types.SimpleNamespace(
        get_inventory=lambda i: {'data': {'systems': []}},
        apply_match=lambda *a: calls.append(('apply', a)) or {'new': [], 'fixed': 0, 'reopened': 0, 'unmuted': []},
        match_failed=lambda *a: calls.append(('failed', a)))
    monkeypatch.setattr(vm, 'db', fdb)
    return calls


def test_an_incomplete_match_does_not_close_findings(fake, monkeypatch):
    monkeypatch.setattr(vm, '_call', lambda *a, **k: {'systems': [{'kind': 'linux', 'not_ready': 'grype'}], 'findings': []})
    vm.match_one(_row('a', 1, None))
    assert fake[-1][0] == 'apply' and fake[-1][1][5] is False
    monkeypatch.setattr(vm, '_call', lambda *a, **k: {'systems': [{'kind': 'linux'}], 'findings': []})
    vm.match_one(_row('a', 1, None))
    assert fake[-1][1][5] is True


def test_a_scanner_error_keeps_the_previous_results(fake, monkeypatch):
    def boom(*a, **k):
        raise vm.ScannerError('scanner unreachable: refused')
    monkeypatch.setattr(vm, '_call', boom)
    assert vm.match_one(_row('a', 1, None)) is None
    assert fake == [('failed', ('c', 'a', 'a', 1, 'scanner unreachable: refused'))]


def test_tick_without_scanner_does_nothing(monkeypatch):
    monkeypatch.setattr(vm, 'db', types.SimpleNamespace(expire_decisions=lambda: [], decisions_to_remind=lambda: [],
                                                        latest_inventories=lambda: pytest.fail('not without a scanner')))
    monkeypatch.setattr(vm, 'status', lambda: None)
    assert vm.tick() == {'skipped': 'scanner not running'}


def _changes(first, new):
    return {'new': new, 'fixed': 0, 'reopened': 0, 'unmuted': [], 'first': first}


@pytest.mark.parametrize('first, muted, expect', [(True, False, []), (False, False, [('new', {'vms': 1, 'kev': 1, 'critical': 1, 'unchecked': 0})]),
                                                  (False, True, [])])
def test_new_urgent_findings_queue_a_mail_except_on_a_first_match(monkeypatch, first, muted, expect):
    queued = []
    new = [{'cve': 'CVE-1', 'package': 'openssl', 'severity': 'critical'}, {'cve': 'CVE-2', 'package': 'x', 'severity': 'high', 'kev': True},
           {'cve': 'CVE-3', 'package': 'x', 'severity': 'medium'}]
    monkeypatch.setattr(vm, 'db', types.SimpleNamespace(
        get_inventory=lambda i: {'data': {'systems': []}}, apply_match=lambda *a: _changes(first, new),
        is_muted=lambda *a: muted, queue_vuln_mail=lambda kind, cid, counts, who=None: queued.append((kind, counts))))
    monkeypatch.setattr(vm, '_call', lambda *a, **k: {'systems': [], 'findings': new})
    vm.match_one(_row('a', 1, None))
    assert queued == expect


def test_a_known_exploited_cve_the_scan_cannot_check_is_mailed_even_on_a_first_match(monkeypatch):
    queued = []
    monkeypatch.setattr(vm, 'db', types.SimpleNamespace(
        get_inventory=lambda i: {'data': {'systems': []}},
        apply_match=lambda *a: dict(_changes(True, [{'cve': 'CVE-1', 'package': 'x', 'severity': 'critical'}]),
                                    unchecked_new=[{'cve': 'CVE-2026-142748'}]),
        is_muted=lambda *a: False, queue_vuln_mail=lambda kind, cid, counts, who=None: queued.append((kind, counts))))
    monkeypatch.setattr(vm, '_call', lambda *a, **k: {'systems': [], 'findings': []})
    vm.match_one(_row('a', 1, None))
    assert queued == [('new', {'vms': 1, 'kev': 0, 'critical': 0, 'unchecked': 1})]


def test_an_automatic_unmute_mails_the_muter(monkeypatch):
    queued = []
    d = {'id': 4, 'cluster_id': 'c', 'cve': 'CVE-1', 'product': 'openssl', 'end_reason': 'kev', 'created_by': 'ann@x.example'}
    monkeypatch.setattr(vm, 'db', types.SimpleNamespace(
        get_inventory=lambda i: {'data': {'systems': []}}, apply_match=lambda *a: dict(_changes(True, []), unmuted=[d]),
        audit=lambda *a, **k: None, queue_vuln_mail=lambda kind, cid, counts, who=None: queued.append((kind, who))))
    monkeypatch.setattr(vm, '_call', lambda *a, **k: {'systems': [], 'findings': []})
    vm.match_one(_row('a', 1, None))
    assert queued == [('unmuted', 'ann@x.example')]
