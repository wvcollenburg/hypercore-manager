"""backup/mitigations.py and the verification round in backup/vulnmatch.py: verified mitigations."""
import importlib
import os
import sys
import types
from datetime import datetime, timedelta, timezone

import pytest

_BACKUP = os.path.join(os.path.dirname(__file__), '..', 'backup')
_CLASH = ('config', 'db', 'log', 'vulnmatch', 'mitigations')


def _import():
    saved = {n: sys.modules.pop(n) for n in _CLASH if n in sys.modules}
    sys.path.insert(0, _BACKUP)
    try:
        return importlib.import_module('mitigations'), importlib.import_module('vulnmatch')
    finally:
        sys.path.remove(_BACKUP)
        for n in _CLASH:
            sys.modules.pop(n, None)
        sys.modules.update(saved)


mit, vulnmatch = _import()

WIN = {'kind': 'windows',
       'services': [{'name': 'Spooler', 'start': 4, 'type': 16}, {'name': 'LanmanServer', 'start': 2, 'type': 32}],
       'firewall': [{'id': '{A1}', 'source': 'local', 'rule': 'v2.30|Action=Block|Active=TRUE|Dir=In|Protocol=6|LPort=445|Name=Block SMB in|'},
                    {'id': 'old', 'source': 'gpo', 'rule': 'v2.30|Action=Block|Active=FALSE|Dir=In|Name=Block RDP|'}],
       'apps': [{'name': 'Notepad++ (64-bit x64)', 'version': '7.8.8'}]}
LIN = {'kind': 'linux', 'services': {'enabled': ['ssh.service', 'cups.service'], 'masked': ['avahi-daemon.service']},
       'firewall': [{'path': '/etc/nftables.conf', 'text': 'tcp dport 631 drop'}],
       'packages': [{'name': 'openssh-server', 'version': '1:9.6'}]}


def test_normalize():
    assert mit.normalize([{'kind': 'absent', 'name': '  telnetd '}]) == [{'kind': 'absent', 'name': 'telnetd'}]
    for bad in ([], [{'kind': 'registry', 'name': 'x'}], [{'kind': 'absent', 'name': ''}], [{'kind': 'absent', 'name': 'a\nb'}],
                [{'kind': 'absent', 'name': 'x'}] * 6, 'Spooler', [None]):
        with pytest.raises(ValueError):
            mit.normalize(bad)


@pytest.mark.parametrize('check, holds', [
    (('service_disabled', 'spooler'), True),                  # Windows ignores case
    (('service_disabled', 'LanmanServer'), False),
    (('service_disabled', 'Print Spooler'), False),           # the display name is not the service name: not found
    (('firewall_rule', 'Block SMB in'), True),
    (('firewall_rule', '{A1}'), True),                         # by its id too
    (('firewall_rule', 'Block RDP'), False),                   # present, disabled
    (('firewall_rule', 'Block WinRM'), False),
    (('absent', 'Notepad++'), False),
    (('absent', 'WinRAR'), True),
])
def test_windows_checks(check, holds):
    got, details = mit.evaluate([{'kind': check[0], 'name': check[1]}], {'systems': [WIN]})
    assert got is holds and len(details) == 1


@pytest.mark.parametrize('check, holds', [
    (('service_disabled', 'avahi-daemon'), True),             # masked
    (('service_disabled', 'cups'), False),                    # enabled
    (('service_disabled', 'rpcbind.service'), True),          # not enabled (said: masking is surer)
    (('firewall_rule', 'dport 631 drop'), True),
    (('firewall_rule', 'dport 22 drop'), False),
    (('absent', 'openssh-server'), False),
    (('absent', 'telnetd'), True),
])
def test_linux_checks(check, holds):
    assert mit.evaluate([{'kind': check[0], 'name': check[1]}], {'systems': [LIN]})[0] is holds


def test_every_check_must_hold_and_an_unread_vm_tells_nothing():
    both = [{'kind': 'service_disabled', 'name': 'Spooler'}, {'kind': 'absent', 'name': 'Notepad++'}]
    assert mit.evaluate(both, {'systems': [WIN]})[0] is False
    assert mit.evaluate(both, {'systems': []}) == (None, ['no operating system was read from this VM'])
    assert mit.evaluate(both, {'systems': [{'kind': 'unknown'}]})[0] is None


class _DB:
    def __init__(self, mutes, inv):
        self.mutes, self.inv, self.ended, self.set, self.mails, self.audits = mutes, inv, [], [], [], []

    def mutes_with_checks(self): return self.mutes
    def get_inventory(self, iid): return {'data': self.inv}
    def end_mitigation(self, did, detail, at): self.ended.append(did); return True
    def set_verify(self, did, state, detail, at): self.set.append((did, state))
    def queue_vuln_mail(self, kind, cid, counts, who): self.mails.append((kind, who, counts))
    def audit(self, *a, **k): self.audits.append(a)


T0 = datetime(2026, 12, 16, 1, 0, tzinfo=timezone.utc)


def _mute(did, checks, read_at, **kw):
    return {'id': did, 'cluster_id': 'c1', 'vm_uuid': 'v1', 'cve': 'CVE-1', 'product': 'Windows', 'checks': checks,
            'created_at': T0, 'created_by': 'ann', 'verify_state': 'pending', 'verified_at': None, 'inventory_id': 5,
            'read_at': read_at, 'vm_name': 'RDS01', **kw}


def test_a_mitigation_that_stopped_holding_lifts_the_mute_only_on_a_newer_read(monkeypatch):
    fails = [{'kind': 'service_disabled', 'name': 'LanmanServer'}]
    d = _DB([_mute(1, fails, T0 - timedelta(hours=2)), _mute(2, fails, T0 + timedelta(hours=1)),
             _mute(3, [{'kind': 'service_disabled', 'name': 'Spooler'}], T0 + timedelta(hours=1)),
             _mute(4, fails, None, inventory_id=None)], {'systems': [WIN]})
    monkeypatch.setattr(vulnmatch, 'db', d)
    assert vulnmatch.verify_mitigations() == 1
    assert d.ended == [2], 'mute 1: the read is from before the mute, the admin may have fixed it since'
    assert (1, 'pending') in d.set and (3, 'holds') in d.set and not any(x[0] == 4 for x in d.set)
    assert d.mails == [('mitigation', 'ann', {'cve': 'CVE-1', 'product': 'Windows', 'vm': 'RDS01'})]
    assert d.audits and d.audits[0][0] == 'vuln.unmute'
    d.set.clear()
    d.mutes = [_mute(3, [{'kind': 'service_disabled', 'name': 'Spooler'}], T0 + timedelta(hours=1), verify_state='holds',
                     verified_at=T0 + timedelta(hours=1))]
    vulnmatch.verify_mitigations()
    assert d.set == [], 'nothing changed: nothing written'


def test_a_partly_read_vm_never_lifts_a_mute(monkeypatch):
    d = _DB([_mute(1, [{'kind': 'absent', 'name': 'Notepad++'}], T0 + timedelta(hours=1))], {'systems': []})
    monkeypatch.setattr(vulnmatch, 'db', d)
    assert vulnmatch.verify_mitigations() == 0 and d.set == [(1, 'unknown')]


# ----------------------------------------------------------------------------- checks the proxy answers
def test_registry_and_config_checks_are_normalized():
    got = mit.normalize([{'kind': 'registry_value', 'key': ' hkey_local_machine/system/CurrentControlSet/Services/Spooler\\ ', 'value': 'Start', 'expect': 4},
                         {'kind': 'config_line', 'path': '/etc/ssh/sshd_config.d/*.conf', 'text': '  PermitRootLogin   no ', 'op': 'present'}])
    assert got == [{'kind': 'registry_value', 'key': r'HKLM\SYSTEM\CurrentControlSet\Services\Spooler', 'value': 'Start', 'op': 'equals', 'expect': '4'},
                   {'kind': 'config_line', 'path': '/etc/ssh/sshd_config.d/*.conf', 'text': 'PermitRootLogin no', 'op': 'present'}]
    assert mit.normalize([{'kind': 'registry_value', 'key': r'HKLM\SOFTWARE\Policies\X', 'value': 'Y', 'op': 'absent', 'expect': 'z'}])[0]['expect'] == ''
    assert mit.check_key(got[0]) == mit.check_key(dict(reversed(list(got[0].items())))), 'key order does not matter'


@pytest.mark.parametrize('check', [
    {'kind': 'registry_value', 'key': r'HKCU\Software\X', 'value': 'a', 'expect': '1'},
    {'kind': 'registry_value', 'key': r'HKLM\SAM\SAM', 'value': 'a', 'expect': '1'},
    {'kind': 'registry_value', 'key': r'HKLM\SOFTWARE\X', 'value': 'a', 'op': 'equals'},
    {'kind': 'registry_value', 'key': r'HKLM\SOFTWARE\X', 'value': 'a', 'op': 'greater', 'expect': '1'},
    {'kind': 'registry_value', 'key': r'HKLM\SOFTWARE\X', 'value': 'DbPassword', 'expect': '1'},
    {'kind': 'registry_value', 'key': r'HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon', 'value': 'DefaultPassword', 'op': 'absent'},
    {'kind': 'registry_value', 'key': r'HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon', 'value': 'DefaultUserName', 'expect': 'x'},
    {'kind': 'config_line', 'path': 'etc/ssh/sshd_config', 'text': 'x'},
    {'kind': 'config_line', 'path': '/etc/../shadow', 'text': 'x'},
    {'kind': 'config_line', 'path': '/etc/*/sshd_config', 'text': 'x'},
    {'kind': 'config_line', 'path': '/etc/shadow', 'text': 'root'},
    {'kind': 'config_line', 'path': '/root/.ssh/authorized_keys', 'text': 'x'},
    {'kind': 'config_line', 'path': '/etc/ssl/private/server.key', 'text': 'x'},
    {'kind': 'config_line', 'path': '/etc/ssh/sshd_config', 'text': ''},
    {'kind': 'config_line', 'path': '/etc/ssh/sshd_config', 'text': 'x', 'op': 'maybe'},
])
def test_bad_or_secret_checks_are_refused_on_saving(check):
    with pytest.raises(ValueError):
        mit.normalize([check])


def test_the_proxy_refuses_what_hcm_refuses():
    """HCM refuses on saving (the admin hears why); the proxy refuses again (it trusts no caller). Both lists in step."""
    import importlib.util
    spec = importlib.util.spec_from_file_location('proxy_checks_for_test', os.path.join(os.path.dirname(__file__), '..', 'proxy', 'checks.py'))
    pchecks = importlib.util.module_from_spec(spec); spec.loader.exec_module(pchecks)
    assert pchecks._SECRET_VALUE.pattern == mit._SECRET_VALUE.pattern
    assert pchecks._SECRET_PATH.pattern == mit._SECRET_PATH.pattern
    for c in [{'kind': 'config_line', 'path': '/etc/shadow', 'text': 'x', 'op': 'present'},
              {'kind': 'registry_value', 'key': r'HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon', 'value': 'DefaultPassword', 'op': 'absent', 'expect': ''}]:
        with pytest.raises(Exception):
            pchecks.validate(dict(c, id='x'))


def test_proxy_answers_decide_and_a_missing_answer_never_lifts():
    reg = mit.normalize([{'kind': 'registry_value', 'key': r'HKLM\SYSTEM\CurrentControlSet\Services\Spooler', 'value': 'Start', 'expect': '4'}])
    k = mit.check_key(reg[0])
    assert mit.proxy_checks(reg + [{'kind': 'absent', 'name': 'x'}]) == [dict(reg[0], id=k)]
    inv = {'systems': [WIN]}
    assert mit.evaluate(reg, inv)[0] is None and 'not checked yet' in mit.evaluate(reg, inv)[1][0]
    assert mit.evaluate(reg, inv, {k: {'holds': True, 'detail': 'Start = 4'}}) == (True, ['Start = 4'])
    assert mit.evaluate(reg, inv, {k: {'holds': False, 'detail': 'Start = 3'}})[0] is False
    got = mit.evaluate(reg, inv, {k: {'holds': None, 'detail': 'no Windows system read'}})
    assert got == (None, ['no Windows system read (cannot tell)'])
    both = reg + [{'kind': 'service_disabled', 'name': 'LanmanServer'}]
    assert mit.evaluate(both, inv, {k: {'holds': None, 'detail': 'x'}})[0] is False, 'a check that fails wins over one unknown'


def test_the_verify_round_uses_the_answers_kept_with_the_scan(monkeypatch):
    reg = mit.normalize([{'kind': 'registry_value', 'key': r'HKLM\SYSTEM\CurrentControlSet\Services\Spooler', 'value': 'Start', 'expect': '4'}])
    k = mit.check_key(reg[0])
    later = T0 + timedelta(hours=1)
    d = _DB([_mute(1, reg, later, check_results={k: {'holds': True, 'detail': 'Start = 4'}}),
             _mute(2, reg, later, check_results=None),
             _mute(3, reg, later, check_results={k: {'holds': False, 'detail': 'Start = 2'}})], {'systems': [WIN]})
    monkeypatch.setattr(vulnmatch, 'db', d)
    assert vulnmatch.verify_mitigations() == 1 and d.ended == [3]
    assert (1, 'holds') in d.set and (2, 'unknown') in d.set, 'no answer yet (an older proxy): unknown, never lifted'
