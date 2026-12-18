"""Push targets (P4): the webhook signature a receiver can check, syslog framing and CEF escaping, what a target
wants, and in-order delivery with retries that give one event up after 24 hours. Network and database faked."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

import push
import push_format as fmt
import rbac

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
C1 = '11111111-1111-1111-1111-111111111111'
C2 = '22222222-2222-2222-2222-222222222222'
EV = {'event_id': 'evt_00000000000000ff', 'time': '2026-12-18T02:41:07Z', 'type': 'backup.failed', 'state': 'open',
      'severity': 'critical', 'dedup_key': f'backup:{C1}:v1', 'cluster_id': C1, 'folder_id': None, 'vm_uuid': 'v1',
      'node_uuid': None, 'title': 'Backup of app|01 failed', 'detail': 'a=b\nc', 'link': 'https://hcm.example.com/',
      'data': {'run_id': 5}}


def test_a_receiver_can_check_the_webhook_signature():
    body, headers = fmt.webhook_request(EV, 'whsec_x', 1_800_000_000)
    assert json.loads(body) == EV and headers['X-HCM-Event-Id'] == EV['event_id']
    assert fmt.verify_signature(body, headers, 'whsec_x', 1_800_000_100)
    assert not fmt.verify_signature(body, headers, 'whsec_y', 1_800_000_100), 'another secret'
    assert not fmt.verify_signature(body + b' ', headers, 'whsec_x', 1_800_000_100), 'a changed body'
    assert not fmt.verify_signature(body, headers, 'whsec_x', 1_800_000_000 + 301), 'a replay after five minutes'


def test_syslog_is_rfc5424_octet_counted():
    frame = fmt.syslog_frame(EV, 'json', 'hcm.example.com', '1.13.0')
    n, _, line = frame.partition(b' ')
    assert int(n) == len(line)
    head = line.decode().split(' ', 7)
    assert head[:7] == ['<130>1', '2026-12-18T02:41:07Z', 'hcm.example.com', 'hcm', '-', 'backup.failed', '-']
    assert json.loads(head[7]) == EV, 'critical in local0 is PRI 130'
    info = fmt.syslog_frame(dict(EV, severity='info'), 'json', 'h', '1').partition(b' ')[2]
    assert info.startswith(b'<134>1 ')


def test_cef_escapes_its_separators():
    rec = fmt.cef(EV, '1.13.0')
    assert rec.startswith('CEF:0|HyperCore Manager|HCM|1.13.0|backup.failed|Backup of app\\|01 failed|10|')
    ext = rec.split('|', 7)[7]
    assert 'msg=a\\=b\\nc' in ext and f'cs1=backup:{C1}:v1' in ext and 'externalId=evt_00000000000000ff' in ext
    assert 'rt=1797561667000' in ext
    frame = fmt.syslog_frame(EV, 'cef', 'h', '1').decode()
    assert ' - backup.failed - CEF:0|' in frame


@pytest.mark.parametrize('url', ['ftp://x/', 'https://user:pw@x/', 'x', '', 'https://x/a b'])
def test_bad_webhook_addresses(url):
    with pytest.raises(ValueError):
        fmt.webhook_url(url)


def test_types_and_severity_filters():
    assert fmt.types('backup.*, vuln.kev_found') == ['backup.*', 'vuln.kev_found']
    with pytest.raises(ValueError):
        fmt.types(['DROP TABLE'])
    t = {'types': ['backup.*', 'vuln.kev_found'], 'min_severity': 'warning', 'vuln_events_from': 'critical'}
    assert push.wanted(t, {'type': 'backup.late', 'severity': 'warning'})
    assert not push.wanted(t, {'type': 'backup.late', 'severity': 'notice'}), 'below the lowest severity'
    assert not push.wanted(t, {'type': 'cluster.condition', 'severity': 'critical'})
    every = {'types': [], 'min_severity': 'info', 'vuln_events_from': 'critical'}
    assert push.wanted(every, {'type': 'access.changed', 'severity': 'info'})
    assert not push.wanted(every, {'type': 'vuln.high_open', 'severity': 'notice'}), 'high only when asked for'
    assert push.wanted(dict(every, vuln_events_from='high'), {'type': 'vuln.high_open', 'severity': 'notice'})


def test_a_target_covers_its_place():
    tree = rbac.Tree(parent={'f1': None, 'f2': None}, level={'f1': 'customer', 'f2': 'customer'},
                     cluster_folder={C1: 'f1', C2: 'f2'})
    assert push.scope_clusters({'scope_kind': 'node', 'node_id': 'f1', 'cluster_id': None}, tree, [C1, C2]) == [C1]
    assert push.scope_clusters({'scope_kind': 'cluster', 'node_id': None, 'cluster_id': C2}, tree, [C1, C2]) == [C2]
    assert push.scope_clusters({'scope_kind': 'cluster', 'node_id': None, 'cluster_id': C2}, tree, [C1]) == []
    assert push.scope_clusters({'scope_kind': 'root', 'node_id': None, 'cluster_id': None}, tree, [C1, C2]) == [C1, C2]


def test_retry_schedule():
    assert [push.retry_delay(n) for n in (1, 2, 3, 4, 5, 9)] == [60, 300, 900, 1800, 1800, 1800]


class World:
    """A target and its event log, faked at push's database edges."""

    def __init__(self, monkeypatch, kind='webhook', **t):
        self.t = {'target_id': 't1', 'name': 'SOC', 'kind': kind, 'enabled': True, 'url': 'https://soc.example/hook',
                  'host': 'siem', 'port': 6514, 'tls': True, 'tls_verify': True, 'format': 'json', 'scope_kind': 'root',
                  'node_id': None, 'cluster_id': None, 'types': [], 'min_severity': 'info', 'vuln_events_from': 'critical',
                  'cursor': 10, 'retry_event': None, 'retry_count': 0, 'retry_first_at': None, 'retry_at': None}
        self.t.update(t)
        self.events = [{'id': i, 'at': NOW, 'type': ty, 'state': 'open', 'severity': sev, 'title': f'e{i}', 'cluster_id': C1}
                       for i, ty, sev in ((11, 'backup.failed', 'critical'), (12, 'vuln.high_open', 'notice'),
                                          (13, 'cluster.condition', 'warning'))]
        self.sent, self.log, self.fail = [], [], set()
        monkeypatch.setattr(push, '_pending', lambda t, cids: [e for e in self.events if e['id'] > t['cursor']])
        monkeypatch.setattr(push, '_secret', lambda t: 'whsec_x')
        monkeypatch.setattr(push, '_log', lambda *a: self.log.append(a))
        monkeypatch.setattr(push, '_advance', self._advance)
        monkeypatch.setattr(push, '_failed', self._failed)
        monkeypatch.setattr(push, '_hostname', lambda: 'hcm')
        monkeypatch.setattr(push, 'send_webhook', self._send)

    def _send(self, t, ev, secret):
        if ev['event_id'] in self.fail:
            return 503, 'HTTP 503 Service Unavailable'
        self.sent.append(ev['event_id'])
        return 200, None

    def _advance(self, tid, cursor, ok):
        self.t.update(cursor=max(self.t['cursor'], cursor), retry_event=None, retry_count=0, retry_first_at=None,
                      retry_at=None)

    def _failed(self, t, event_id, status, error, now):
        same = t.get('retry_event') == event_id
        count = (t['retry_count'] if same else 0) + 1
        first = t['retry_first_at'] if same and t['retry_first_at'] else now
        if now - first >= push.GIVE_UP_AFTER:
            self.t.update(cursor=event_id, retry_event=None, retry_count=0, retry_first_at=None, retry_at=None)
            self.log.append(('dead', event_id))
        else:
            self.t.update(retry_event=event_id, retry_count=count, retry_first_at=first,
                          retry_at=now + timedelta(seconds=push.retry_delay(count)))

    def run(self, now):
        return push.deliver_target(dict(self.t), [C1], 'https://hcm.example.com', '1.13.0', now=now)


def test_delivery_in_order_skipping_what_the_target_does_not_want(monkeypatch):
    w = World(monkeypatch)
    assert w.run(NOW) == {'sent': 2, 'skipped': 1, 'failed': 0}
    assert w.sent == ['evt_000000000000000b', 'evt_000000000000000d'] and w.t['cursor'] == 13
    assert w.run(NOW) == {'sent': 0, 'skipped': 0, 'failed': 0}


def test_a_failure_holds_the_order_retries_and_gives_up_after_a_day(monkeypatch):
    w = World(monkeypatch)
    w.fail.add('evt_000000000000000d')
    assert w.run(NOW) == {'sent': 1, 'skipped': 1, 'failed': 1}
    assert w.t['cursor'] == 12 and w.t['retry_event'] == 13, 'what went out is kept; the failed one waits'
    assert w.run(NOW + timedelta(seconds=30))['failed'] == 0, 'not before its retry time'
    w.run(NOW + timedelta(seconds=61))
    assert w.t['retry_count'] == 2
    w.events.append({'id': 14, 'at': NOW, 'type': 'backup.late', 'state': 'open', 'severity': 'warning', 'title': 'x',
                     'cluster_id': C1})
    w.run(NOW + timedelta(hours=25))
    assert ('dead', 13) in w.log and w.t['cursor'] >= 13
    w.run(NOW + timedelta(hours=25, seconds=1))
    assert w.sent[-1] == 'evt_000000000000000e', 'the next event goes after the dead one'


def _resolves_to(monkeypatch, *ips):
    monkeypatch.setattr(push.socket, 'getaddrinfo',
                        lambda host, port, type=0: [(2, 1, 6, '', (ip, port)) for ip in ips])


@pytest.mark.parametrize('ip', ['127.0.0.1', '::1', '169.254.169.254', '0.0.0.0', '224.0.0.1', '::ffff:127.0.0.1'])
def test_never_to_hcm_itself_or_cloud_metadata_not_even_from_the_root(monkeypatch, ip):
    _resolves_to(monkeypatch, ip)
    with pytest.raises(push.AddressRefused):
        push.check_address('siem.example.com', 514, root_placed=True)


@pytest.mark.parametrize('ip', ['10.0.0.5', '172.18.0.3', '192.168.1.10', 'fd00::5', '::ffff:10.0.0.5'])
def test_private_addresses_only_for_a_target_on_the_whole_installation(monkeypatch, ip):
    """A customer admin must not reach the MSP's management network or HCM's own services (backup, influxdb)."""
    _resolves_to(monkeypatch, ip)
    assert push.check_address('siem.lan', 514, root_placed=True) == ip
    with pytest.raises(push.AddressRefused):
        push.check_address('siem.lan', 514, root_placed=False)


def test_one_bad_address_among_several_refuses_the_name(monkeypatch):
    _resolves_to(monkeypatch, '93.184.215.14', '10.0.0.5')
    with pytest.raises(push.AddressRefused):
        push.check_address('rebind.example.com', 443, root_placed=False)
    _resolves_to(monkeypatch, '93.184.215.14')
    assert push.check_address('siem.example.com', 443, root_placed=False) == '93.184.215.14'


def test_a_refused_webhook_address_is_a_failed_attempt_without_a_connection(monkeypatch):
    _resolves_to(monkeypatch, '10.0.0.5')
    monkeypatch.setattr(push.urllib.request, 'build_opener', lambda *a: pytest.fail('no connection may be made'))
    t = {'url': 'http://backup:8090/hook', 'tls_verify': True, 'scope_kind': 'node'}
    status, err = push.send_webhook(t, EV, 'whsec_x')
    assert status is None and 'private address' in err


def test_a_syslog_connection_goes_to_the_checked_address(monkeypatch):
    _resolves_to(monkeypatch, '93.184.215.14')
    seen = []
    monkeypatch.setattr(push.socket, 'create_connection', lambda addr, timeout=None: seen.append(addr) or object())
    push.SyslogConnection({'host': 'siem.example.com', 'port': 6514, 'tls': False, 'scope_kind': 'cluster'})
    assert seen == [('93.184.215.14', 6514)], 'connect to the address that was checked, not a second lookup'


def test_a_redirect_is_not_followed():
    import urllib.request
    h = push._NoRedirect()
    assert h.redirect_request(urllib.request.Request('https://a.example/'), None, 302, 'Found', {},
                              'http://169.254.169.254/') is None
