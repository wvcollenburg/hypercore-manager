"""dashboard/vuln_mail.py — per folder to the closest admin, unmute/expiry notices to the muter, counts only."""
import mail_texts
import vuln_mail as vm


def test_group_new_per_folder_and_notices_per_muter():
    rows = [{'id': 1, 'kind': 'new', 'folder_id': 'f1', 'recipient': None, 'counts': {'vms': 1, 'kev': 2, 'critical': 3}},
            {'id': 2, 'kind': 'new', 'folder_id': 'f1', 'recipient': None, 'counts': {'vms': 1, 'kev': 0, 'critical': 1}},
            {'id': 3, 'kind': 'unmuted', 'folder_id': 'f1', 'recipient': 'Ann@x.example'},
            {'id': 4, 'kind': 'expiring', 'folder_id': 'f2', 'recipient': 'gone@x.example'}]
    g = vm.group(rows, {'ann@x.example'})
    assert [r['id'] for r in g[('new', 'f1', None)]] == [1, 2]
    assert [r['id'] for r in g[('unmuted', 'f1', 'Ann@x.example')]] == [3]
    assert [r['id'] for r in g[('expiring', 'f2', None)]] == [4], 'muter not mailable: the closest admin'
    kind, values = vm.compose('new', g[('new', 'f1', None)], 'Prod', 'https://hcm')
    assert kind == 'vuln_new' and (values['vms'], values['kev'], values['critical']) == (2, 2, 4)
    assert values['unchecked'] == 0, 'rows queued before 1.10.0 carry no unchecked count'
    assert all('{unchecked}' in mail_texts.TEXTS[lang]['vuln_new'][1] for lang in mail_texts.LANGS)


def test_vulnerability_mails_carry_no_findings():
    for lang in mail_texts.LANGS:
        for k in ('vuln_new', 'vuln_unmuted', 'vuln_expiring', 'vuln_mitigation'):
            subject, body = mail_texts.TEXTS[lang][k]
            assert '{items}' not in body and 'CVE-' not in body and '{cve}' not in body, (lang, k)


def test_a_lapsed_mitigation_goes_to_the_muter_and_the_closest_admin_once():
    assert vm.recipients('mitigation', 'ann@x.example', ['boss@x.example', 'ann@x.example']) == ['ann@x.example', 'boss@x.example']
    assert vm.recipients('mitigation', None, ['boss@x.example']) == ['boss@x.example']
    assert vm.recipients('unmuted', 'ann@x.example', ['boss@x.example']) == ['ann@x.example']
    kind, values = vm.compose('mitigation', [{'id': 1}, {'id': 2}], 'Prod', 'https://hcm')
    assert kind == 'vuln_mitigation' and values['n'] == 2
