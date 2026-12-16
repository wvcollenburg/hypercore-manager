"""The vulnerability scanner service (scanner/): source parsing, SBOM building, matching, the HTTP API."""
import gzip
import importlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import threading
import urllib.request
import zipfile
from datetime import date
from http.server import ThreadingHTTPServer

import pytest

_SCANNER = os.path.join(os.path.dirname(__file__), '..', 'scanner')
_CLASH = ('store', 'sources', 'matching', 'server', 'unchecked')


def _import():
    saved = {n: sys.modules.pop(n) for n in _CLASH if n in sys.modules}
    sys.path.insert(0, _SCANNER)
    try:
        return {n: importlib.import_module(n) for n in _CLASH}
    finally:
        sys.path.remove(_SCANNER)
        for n in _CLASH:
            sys.modules.pop(n, None)
        sys.modules.update(saved)


M = _import()
store_mod, sources, matching, server, unchecked = M['store'], M['sources'], M['matching'], M['server'], M['unchecked']


@pytest.fixture
def st(tmp_path):
    return store_mod.Store(str(tmp_path / 'scanner.db'))


# ----------------------------------------------------------------------------------------------- MSRC
def _msrc_doc():
    return {
        'ProductTree': {'FullProductName': [
            {'ProductID': '1', 'Value': 'Windows Server 2016'},
            {'ProductID': '2', 'Value': 'Windows Server 2016 (Server Core installation)'},
            {'ProductID': '3', 'Value': 'Windows 10 Version 1607 for x64-based Systems'},
            {'ProductID': '4', 'Value': 'Microsoft Office 2019'},
            # .NET Framework, as MSRC writes it (2025-Oct to 2026-Dec documents)
            {'ProductID': '10', 'Value': 'Microsoft .NET Framework 3.5 AND 4.6.2/4.7/4.7.1/4.7.2 on Windows Server 2016'},
            {'ProductID': '11', 'Value': 'Microsoft .NET Framework 4.8 on Windows Server 2016'},
            {'ProductID': '12', 'Value': 'Microsoft .NET Framework 4.6.2/4.7/4.7.1/4.7.2 on Windows Server 2016 (Server Core installation)'},
            {'ProductID': '13', 'Value': 'Microsoft Dynamics 365 (on-premises) version 9.1 on Microsoft .NET Framework 3.5 AND 4.8.1'},
            {'ProductID': '14', 'Value': 'Microsoft .NET Framework 3.5 AND 4.8.1 on Windows Server 2022'},
            {'ProductID': '15', 'Value': 'Microsoft .NET Framework 3.5 on Windows Server 2012'},
            {'ProductID': '16', 'Value': 'Microsoft .NET Framework 3.5 AND 4.8 on Windows 10 Version 1809 for 32-bit Systems'}]},
        'Vulnerability': [
            {'CVE': 'CVE-2026-0001', 'Title': {'Value': 'Kernel EoP'},
             'Threats': [{'Type': 3, 'Description': {'Value': 'Important'}, 'ProductID': ['1', '2', '3']},
                         {'Type': 1, 'Description': {'Value': 'Publicly Disclosed:No;Exploited:Yes'}, 'ProductID': ['1']}],
             'CVSSScoreSets': [{'BaseScore': 7.8, 'ProductID': ['1', '2', '3']}],
             'Remediations': [{'Type': 2, 'FixedBuild': '10.0.14393.9784', 'Description': {'Value': '5143581'},
                               'ProductID': ['1', '2', '3']},
                              {'Type': 2, 'FixedBuild': '16.0.1', 'Description': {'Value': '1'}, 'ProductID': ['4']},
                              {'Type': 5, 'Description': {'Value': 'workaround'}, 'ProductID': ['1']}]},
            {'CVE': 'CVE-2026-0020', 'Title': {'Value': '.NET Framework Remote Code Execution Vulnerability'},
             'Threats': [{'Type': 3, 'Description': {'Value': 'Critical'}, 'ProductID': ['10', '11', '12', '14', '15', '16']},
                         {'Type': 1, 'Description': {'Value': 'Publicly Disclosed:No;Exploited:Yes'}, 'ProductID': ['10', '11']}],
             'CVSSScoreSets': [{'BaseScore': 9.8, 'ProductID': ['10', '11', '12', '14', '15', '16']}],
             'Remediations': [{'Type': 2, 'FixedBuild': '2.0.50727.8990 AND 4.7.4152.0', 'Description': {'Value': '5134786'}, 'ProductID': ['10']},
                              {'Type': 2, 'FixedBuild': '4.8.4813.0', 'Description': {'Value': '5137295'}, 'ProductID': ['11']},
                              {'Type': 2, 'FixedBuild': '10.0.14393.8519', 'Description': {'Value': '5066836'}, 'ProductID': ['12']},
                              {'Type': 2, 'FixedBuild': '9.1.0051.0043', 'Description': {'Value': 'Release Notes'}, 'ProductID': ['13']},
                              {'Type': 2, 'FixedBuild': '2.0.50727.9182 & 3.0.30729.9168 & 4.8.1.09320.02', 'Description': {'Value': '5101005'}, 'ProductID': ['14']},
                              {'Type': 2, 'FixedBuild': '2.0.50727.8983 & 3.0.30729.8978', 'Description': {'Value': '5100984'}, 'ProductID': ['15']},
                              {'Type': 2, 'FixedBuild': '4.8.04798.02', 'Description': {'Value': '5066738'}, 'ProductID': ['16']},
                              {'Type': 3, 'Description': {'Value': 'Release notes'}, 'ProductID': ['10']}]},
            {'CVE': 'CVE-2026-0002', 'Title': {'Value': 'Old one'},
             'Threats': [{'Type': 3, 'Description': {'Value': 'Critical'}, 'ProductID': ['1']}],
             'Remediations': [{'Type': 2, 'FixedBuild': '10.0.14393.9000', 'Description': {'Value': '5000000'},
                               'ProductID': ['1']}]},
        ]}


def test_parse_msrc_keeps_windows_fixes_only():
    rows = sources.parse_msrc(_msrc_doc(), '2026-Dec')
    assert {(r[0], r[2]) for r in rows} == {('CVE-2026-0001', 'Windows Server 2016'),
                                            ('CVE-2026-0001', 'Windows Server 2016 (Server Core installation)'),
                                            ('CVE-2026-0001', 'Windows 10 Version 1607 for x64-based Systems'),
                                            ('CVE-2026-0002', 'Windows Server 2016')}
    r = next(r for r in rows if r[0] == 'CVE-2026-0001' and r[1] == '1')
    assert r[3:10] == ('10.0.14393', 9784, 'KB5143581', 'Important', 1, 7.8, 'Kernel EoP')
    assert next(r for r in rows if r[1] == '2')[7] == 0, 'exploited is per product'


def _load_msrc(st):
    index = {'value': [{'ID': '2026-Dec', 'CurrentReleaseDate': '2026-12-09'}, {'ID': '2010-Jan', 'CurrentReleaseDate': 'x'}]}
    calls = []

    def get(url, accept='*/*'):
        calls.append(url)
        return json.dumps(index if url == sources.MSRC_INDEX else _msrc_doc()).encode()
    sources.refresh_msrc(st, get=get, now=__import__('datetime').datetime(2026, 12, 15))
    return calls


def test_refresh_msrc_reads_recent_changed_documents_only(st):
    calls = _load_msrc(st)
    assert calls == [sources.MSRC_INDEX, sources.MSRC_DOC.format(id='2026-Dec')], 'documents older than 6 years skipped'
    assert st.sources()['msrc']['built'] == '2026-Dec'
    calls = _load_msrc(st)
    assert calls == [sources.MSRC_INDEX], 'an unchanged document is not read again'


def test_fetch_retries_a_stalled_read(monkeypatch):
    attempts = []

    class Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def urlopen(req, timeout):
        attempts.append(1)
        if len(attempts) < 3:
            raise TimeoutError('The read operation timed out')
        return Resp(b'ok')
    monkeypatch.setattr(sources.urllib.request, 'urlopen', urlopen)
    monkeypatch.setattr(sources.time, 'sleep', lambda s: None)
    assert sources.fetch('https://x') == b'ok' and len(attempts) == 3
    attempts.clear()
    monkeypatch.setattr(sources.urllib.request, 'urlopen', lambda req, timeout: (_ for _ in ()).throw(TimeoutError('t')))
    with pytest.raises(TimeoutError):
        sources.fetch('https://x')


def test_kev_epss_eol(st):
    kev = {'dateReleased': '2026-12-15', 'vulnerabilities': [{'cveID': 'CVE-2026-0002', 'dateAdded': '2026-12-01',
                                                              'knownRansomwareCampaignUse': 'Known'}]}
    sources.refresh_kev(st, get=lambda url, accept='*/*': json.dumps(kev).encode())
    epss = gzip.compress(b'#model_version:v2025.03.14,score_date:2026-12-15T12:00:00Z\ncve,epss,percentile\n'
                         b'CVE-2026-0001,0.5,0.99\nCVE-2026-0002,0.01,0.2\n')
    sources.refresh_epss(st, get=lambda url, accept='*/*': epss)
    cycles = {'windows-server': [{'cycle': '2016', 'latest': '10.0.14393', 'eol': '2027-01-12', 'support': '2022-01-11',
                                  'extendedSupport': '2030-01-08', 'lts': True},
                                 {'cycle': '1809-sac', 'latest': '10.0.17763', 'eol': '2020-11-10', 'lts': False},
                                 {'cycle': '2019', 'latest': '10.0.17763', 'eol': '2029-01-09', 'lts': True}],
              'windows': [{'cycle': '11-24h2-e', 'latest': '10.0.26100', 'eol': '2027-10-12'},
                          {'cycle': '11-24h2-w', 'latest': '10.0.26100', 'eol': '2026-10-13'},
                          {'cycle': '10-22h2', 'latest': '10.0.19045', 'eol': '2025-10-14'}],
              'ubuntu': [{'cycle': '24.04', 'eol': '2029-05-31', 'support': '2026-09-01', 'extendedSupport': '2036-04-25', 'lts': True},
                         {'cycle': '20.04', 'eol': '2025-05-29', 'lts': True}],
              'rhel': [{'cycle': '9', 'eol': '2032-05-31'}]}

    def get(url, accept='*/*'):
        p = url.rsplit('/', 1)[-1][:-5]
        if p not in cycles:
            raise OSError('404')
        return json.dumps(cycles[p]).encode()
    sources.refresh_eol(st, get=get)
    assert 'not read' in st.sources()['eol']['detail']
    with st.connect() as c:
        assert c.execute('SELECT ransomware FROM kev').fetchone()[0] == 'Known'
        assert c.execute('SELECT score FROM epss WHERE cve = ?', ('CVE-2026-0001',)).fetchone()[0] == 0.5
    assert st.sources()['epss']['built'] == '2026-12-15T12:00:00Z'


@pytest.fixture
def loaded(st):
    _load_msrc(st)
    test_kev_epss_eol(st)
    return st


def test_eol_status(loaded):
    today = date(2026, 12, 15)
    srv = {'kind': 'windows', 'os': {'ProductName': 'Windows Server 2016 Datacenter', 'CurrentBuild': '14393',
                                     'InstallationType': 'Server'}}
    e = matching.eol_status(loaded, srv, today)
    assert (e['cycle'], e['status'], e['extended']) == ('2016', 'eol-soon', '2030-01-08')
    srv19 = {'kind': 'windows', 'os': {'ProductName': 'Windows Server 2019 Standard', 'CurrentBuild': '17763',
                                       'InstallationType': 'Server'}}
    assert matching.eol_status(loaded, srv19, today)['cycle'] == '2019', 'the LTSC cycle, not the SAC one'
    w11 = {'kind': 'windows', 'os': {'ProductName': 'Windows 10 Pro', 'EditionID': 'Professional', 'CurrentBuild': '26100',
                                     'InstallationType': 'Client'}}
    assert matching.eol_status(loaded, w11, today)['cycle'] == '11-24h2-w'
    assert matching.eol_status(loaded, w11, today)['status'] == 'eol'
    w11['os']['EditionID'] = 'Enterprise'
    assert matching.eol_status(loaded, w11, today)['cycle'] == '11-24h2-e'
    w10 = {'kind': 'windows', 'os': {'EditionID': 'Professional', 'CurrentBuild': '19045'}}
    assert matching.eol_status(loaded, w10, today)['cycle'] == '10-22h2'
    ub = {'kind': 'linux', 'os': {'ID': 'ubuntu', 'VERSION_ID': '24.04'}}
    assert matching.eol_status(loaded, ub, today)['status'] == 'security-only'
    rh = {'kind': 'linux', 'os': {'ID': 'rhel', 'VERSION_ID': '9.4'}}
    assert matching.eol_status(loaded, rh, today)['cycle'] == '9'
    assert matching.eol_status(loaded, {'kind': 'linux', 'os': {'ID': 'gentoo', 'VERSION_ID': '2'}}, today) is None


# ----------------------------------------------------------------------------------------------- Windows
def _win(ubr, itype='Server'):
    return {'ProductName': 'Windows Server 2016 Datacenter', 'CurrentBuild': '14393', 'UBR': ubr, 'InstallationType': itype}


def test_windows_findings_by_build_and_revision(loaded):
    found, cu = matching.windows_findings(loaded, _win(8000))
    assert set(k[1] for k in found) == {'CVE-2026-0001', 'CVE-2026-0002'}
    f = found[('Windows', 'CVE-2026-0001')]
    assert (f['fixed'], f['kb'], f['severity'], f['exploited']) == ('10.0.14393.9784', 'KB5143581', 'high', True)
    assert cu == {'build': '10.0.14393.9784', 'kb': 'KB5143581', 'month': '2026-Dec'}
    found, _ = matching.windows_findings(loaded, _win(9500))
    assert set(k[1] for k in found) == {'CVE-2026-0001'}, 'fixed in 9000: installed 9500 has it'
    found, cu = matching.windows_findings(loaded, _win(9784))
    assert found == {} and cu is None
    found, _ = matching.windows_findings(loaded, _win(8000, 'Server Core'))
    assert set(k[1] for k in found) == {'CVE-2026-0001'}, 'Server Core rows only'
    assert not found[('Windows', 'CVE-2026-0001')]['exploited']


def test_windows_not_ready_without_msrc(st):
    with pytest.raises(matching.NotReady):
        matching.windows_findings(st, _win(8000))
    with st.connect() as c:                     # the first download half done: still not ready
        c.execute("INSERT INTO msrc_docs (id, current) VALUES ('2021-Jan', 'x')")
    with pytest.raises(matching.NotReady):
        matching.windows_findings(st, _win(8000))


# ----------------------------------------------------------------------------------------------- .NET Framework
def test_parse_msrc_dotnet_reads_every_way_msrc_writes_a_fix():
    rows = {r[1]: r for r in sources.parse_msrc_dotnet(_msrc_doc(), '2026-Dec')}
    assert set(rows) == {'10', '11', '12', '14', '15', '16'}, 'Dynamics "on .NET Framework" is not .NET Framework'
    assert rows['10'][3:10] == ('Windows Server 2016', '4.6.2-4.7.2', 1, '4.7.4152.0', '2.0.50727.8990', 'KB5134786', 'Critical')
    assert rows['10'][10] == 1 and rows['11'][10] == 1 and rows['14'][10] == 0, 'exploited is per product'
    assert rows['11'][4:8] == ('4.8', 0, '4.8.4813.0', None)
    assert rows['12'][3] == 'Windows Server 2016 (Server Core installation)' and rows['12'][6] == '10.0.14393.8519', \
        'a fix that comes with Windows: its build'
    assert rows['14'][4:8] == ('4.8.1', 1, '4.8.9320.2', '2.0.50727.9182'), '"&", the 3.0 part ignored, 4.8.1 five numbers'
    assert rows['15'][4:8] == (None, 1, None, '2.0.50727.8983'), 'a 3.5-only product: the 2.0 runtime only'
    assert rows['16'][6] == '4.8.4798.2'
    assert sources.dotnet_family('3.5 AND 4.7.2') == ('4.6.2-4.7.2', True)
    assert sources.dotnet_family('2.0 Service Pack 2') == (None, True)


def test_a_store_from_before_reads_its_msrc_documents_once_more(tmp_path):
    path = str(tmp_path / 'old.db')
    with sqlite3.connect(path) as c:
        c.execute('CREATE TABLE msrc_docs (id TEXT PRIMARY KEY, current TEXT)')
        c.execute("INSERT INTO msrc_docs VALUES ('2026-Dec', '2026-12-09')")
    s = store_mod.Store(path)
    with pytest.raises(matching.NotReady):
        matching.dotnet_findings(s, _rds01())
    assert _load_msrc(s)[1:] == [sources.MSRC_DOC.format(id='2026-Dec')], 'unchanged, but read again for .NET Framework'
    with s.connect() as c:
        assert c.execute('SELECT COUNT(*) FROM msrc_dotnet').fetchone()[0] == 6
        assert c.execute('SELECT COUNT(*) FROM msrc_docs WHERE dotnet = 0').fetchone()[0] == 0
    assert _load_msrc(s) == [sources.MSRC_INDEX], 'and only once'


def _rds01(release=394802, v4='4.7.4101.0', v2='2.0.50727.8980', v35=True, itype='Server', ubr=9140):
    return {'kind': 'windows', 'os': dict(_win(ubr, itype)),
            'products': {'dotnet_framework': {'release': release, 'version': '4.6.01586', 'v35': v35},
                         'dotnet_files': {k: v for k, v in (('v4', v4), ('v2', v2)) if v}},
            'services': [{'name': 'W3SVC', 'start': 4}], 'apps': []}


def test_dotnet_findings_by_family_and_file_version(loaded):
    found, upd, why = matching.dotnet_findings(loaded, _rds01())
    assert why is None and list(found) == [('.NET Framework', 'CVE-2026-0020')]
    f = found[('.NET Framework', 'CVE-2026-0020')]
    assert (f['installed'], f['fixed'], f['kb'], f['severity'], f['exploited'], f['source']) == \
        ('4.7.4101.0', '4.7.4152.0', 'KB5134786', 'critical', True, 'msrc-dotnet'), '4.6.2 on 2016: the 4.6.2-4.7.2 product, not 4.8'
    assert upd == {'target': '4.7.4152.0', 'kb': 'KB5134786', 'month': '2026-Dec', 'family': '4.6.2-4.7.2', 'installed': '4.7.4101.0',
                   'with_windows': False}
    with loaded.connect() as c:                  # Server 2016: the same KB is Windows' own cumulative update
        c.execute("UPDATE msrc SET kb = 'KB5134786' WHERE cve = 'CVE-2026-0002'")
    assert matching.dotnet_findings(loaded, _rds01())[1]['with_windows'] is True
    assert matching.dotnet_findings(loaded, _rds01(v4='4.7.4152.0', v2='2.0.50727.8990'))[0] == {}, 'updated'
    found, _, _ = matching.dotnet_findings(loaded, _rds01(v4='4.7.4152.0'))
    assert found[('.NET Framework', 'CVE-2026-0020')]['installed'] == '2.0.50727.8980', '3.5 not yet updated'
    assert matching.dotnet_findings(loaded, _rds01(v4='4.7.4152.0', v35=False))[0] == {}, '3.5 not enabled: its old files do not count'
    found, upd, _ = matching.dotnet_findings(loaded, _rds01(release=528449, v4='4.8.4795.0', v2=None))
    assert found[('.NET Framework', 'CVE-2026-0020')]['fixed'] == '4.8.4813.0' and upd['kb'] == 'KB5137295', '4.8 on 2016'
    assert matching.dotnet_findings(loaded, _rds01(release=528449, v4='4.8.4813.0', v2=None))[0] == {}
    core = _rds01(v4='4.7.4152.0', v2=None, itype='Server Core', ubr=8000)
    assert matching.dotnet_findings(loaded, core)[0][('.NET Framework', 'CVE-2026-0020')]['fixed'] == '10.0.14393.8519', \
        'fixed with Windows itself: the Windows build counts'
    assert matching.dotnet_findings(loaded, dict(core, os=_win(8519, 'Server Core')))[0] == {}
    assert matching.dotnet_findings(loaded, _rds01(release=394271)) == ({}, None, 'unsupported'), '4.6.1: no fixes anymore'
    assert matching.dotnet_findings(loaded, dict(_rds01(), products={'dotnet_framework': {'release': 394802}})) == ({}, None, 'proxy')
    w2019 = dict(_rds01(), os={'ProductName': 'Windows Server 2019 Standard', 'CurrentBuild': '17763', 'UBR': 1, 'InstallationType': 'Server'})
    assert matching.dotnet_findings(loaded, w2019) == ({}, None, 'os'), 'no .NET rows for this Windows: said so, not "clean"'
    assert matching._os_fits('Windows 10 version 1809', {'windows 10 version 1809 for x64-based systems'})
    assert not matching._os_fits('Windows Server 2012', {'windows server 2012 r2'})
    assert not matching._os_fits('Windows 10 Version 1809 for 32-bit Systems', {'windows 10 version 1809 for x64-based systems'})


def test_match_makes_dotnet_one_update_to_install_and_drops_it_from_check_by_hand(loaded, tmp_path, monkeypatch):
    net = {'cve': 'CVE-2026-0020', 'vendor': 'Microsoft', 'product': '.NET Framework', 'added': '2026-12-09', 'dotnet_checked': True}
    monkeypatch.setattr(matching.unchecked, 'recent', lambda *a, **k: [net])
    out = matching.match({'systems': [_rds01()]}, loaded, str(tmp_path), today=date(2026, 12, 15))
    g = next(g for g in out['remediations'] if g['key'] == 'dotnet')
    assert (g['kind'], g['kb'], g['target'], g['cves'], g['kev']) == ('dotnet-update', 'KB5134786', '4.7.4152.0', 1, 1)
    assert out['unchecked'] == [] and out['systems'][0]['dotnet']['state'] == 'checked'
    old_proxy = dict(_rds01(), products={'dotnet_framework': {'release': 394802, 'version': '4.6.01586'}})
    out = matching.match({'systems': [old_proxy]}, loaded, str(tmp_path), today=date(2026, 12, 15))
    assert [u['cve'] for u in out['unchecked']] == ['CVE-2026-0020'], 'not checkable here: by hand, as before'
    assert any('older than 0.7.1' in n for n in out['notes'])
    out = matching.match({'systems': [_rds01(release=394271)]}, loaded, str(tmp_path), today=date(2026, 12, 15))
    assert out['remediations'][0]['kind'] == 'dotnet-eol' and out['unchecked'], 'out of support: first, and by hand'


# ----------------------------------------------------------------------------------------------- winget
def _winget(path):
    db = sqlite3.connect(path)
    db.executescript('''
        CREATE TABLE ids(rowid INTEGER PRIMARY KEY, id TEXT); CREATE TABLE versions(rowid INTEGER PRIMARY KEY, version TEXT);
        CREATE TABLE manifest(rowid INTEGER PRIMARY KEY, id INT, name INT, moniker INT, version INT);
        CREATE TABLE norm_names(rowid INTEGER PRIMARY KEY, norm_name TEXT); CREATE TABLE norm_names_map(manifest INT, norm_name INT);
        CREATE TABLE norm_publishers(rowid INTEGER PRIMARY KEY, norm_publisher TEXT); CREATE TABLE norm_publishers_map(manifest INT, norm_publisher INT);
        CREATE TABLE upgradecodes(rowid INTEGER PRIMARY KEY, upgradecode TEXT); CREATE TABLE upgradecodes_map(manifest INT, upgradecode INT);
        CREATE TABLE productcodes(rowid INTEGER PRIMARY KEY, productcode TEXT); CREATE TABLE productcodes_map(manifest INT, productcode INT);''')
    pkgs = [('Notepad++.Notepad++', ['8.9.1', '8.10'], 'notepad', 'notepadteam', None, None),
            ('ndd.Notepad--', ['3.0'], 'notepad', 'ndd', None, None),
            ('PuTTY.PuTTY', ['0.85.0.0'], 'putty', 'simontatham', None, '{PRODUCT-PUTTY}'),
            ('Microsoft.VCRedist.2013.x64', ['12.0.40664.0'], 'microsoftvisualc2013redistributable', 'microsoft', '{UP-X64}', None),
            ('Microsoft.VCRedist.2013.x86', ['12.0.40664.0'], 'microsoftvisualc2013redistributable', 'microsoft', None, None),
            ('Google.Chrome', ['159.0.1'], 'googlechrome', 'google', None, None)]
    m = 0
    for i, (pid, vers, nn, pub, up, pc) in enumerate(pkgs, 1):
        db.execute('INSERT INTO ids VALUES (?, ?)', (i, pid))
        for v in vers:
            m += 1
            db.execute('INSERT INTO versions VALUES (?, ?)', (m, v))
            db.execute('INSERT INTO manifest VALUES (?, ?, 0, 0, ?)', (m, i, m))
            db.execute('INSERT OR IGNORE INTO norm_names VALUES ((SELECT rowid FROM norm_names WHERE norm_name = ?), ?)', (nn, nn))
            db.execute('INSERT INTO norm_names_map VALUES (?, (SELECT rowid FROM norm_names WHERE norm_name = ?))', (m, nn))
            db.execute('INSERT INTO norm_publishers (norm_publisher) VALUES (?)', (pub,))
            db.execute('INSERT INTO norm_publishers_map VALUES (?, last_insert_rowid())', (m,))
            if up:
                db.execute('INSERT INTO upgradecodes (upgradecode) VALUES (?)', (up,))
                db.execute('INSERT INTO upgradecodes_map VALUES (?, last_insert_rowid())', (m,))
            if pc:
                db.execute('INSERT INTO productcodes (productcode) VALUES (?)', (pc,))
                db.execute('INSERT INTO productcodes_map VALUES (?, last_insert_rowid())', (m,))
    db.commit()
    db.close()


def test_norm_name_and_publisher():
    assert matching.norm_name('Microsoft Visual C++ 2013 Redistributable (x64) - 12.0.30501') == 'microsoftvisualc2013redistributable'
    assert matching.norm_name('PuTTY release 0.74 (64-bit)') == 'putty'
    assert matching.norm_name('Notepad++ (64-bit x64)') == 'notepad'
    assert matching.norm_publisher('Google LLC') == 'google'
    assert matching.norm_publisher('Microsoft Corporation') == 'microsoft'
    assert matching.norm_publisher('Notepad++ Team') == 'notepadteam'


def test_winget_app_status(tmp_path):
    _winget(str(tmp_path / 'index.db'))
    wg = matching.Winget(str(tmp_path / 'index.db'))
    apps = [{'name': 'Notepad++ (64-bit x64)', 'version': '7.8.8', 'publisher': 'Notepad++ Team', 'key': 'Notepad++'},
            {'name': 'PuTTY release 0.74 (64-bit)', 'version': '0.74.0.0', 'key': '{product-putty}'},
            {'name': 'Microsoft Visual C++ 2013 Redistributable (x64) - 12.0.30501', 'version': '12.0.30501.0',
             'key': '{X}', 'upgrade_code': '{up-x64}', 'publisher': 'Microsoft Corporation'},
            {'name': 'Microsoft Visual C++ 2013 Redistributable (x86) - 12.0.30501', 'version': '12.0.30501.0',
             'key': '{Y}', 'publisher': 'Microsoft Corporation'},
            {'name': 'Google Chrome', 'version': '159.0.1', 'publisher': 'Google LLC', 'key': 'Google Chrome'},
            {'name': 'Notepad++ (64-bit x64)', 'version': '7.8.9', 'publisher': 'Somebody Else', 'key': 'np'},
            {'name': 'Line of business app', 'version': '1.0', 'key': 'lob'}]
    out = {(a['name'], a['publisher']): a for a in matching.app_status(wg, apps)}
    wg.close()
    a = out[('Notepad++ (64-bit x64)', 'Notepad++ Team')]
    assert (a['how'], a['winget_id'], a['latest'], a['status']) == ('name', 'Notepad++.Notepad++', '8.10', 'outdated')
    assert out[('PuTTY release 0.74 (64-bit)', None)]['how'] == 'product-code'
    vc64 = out[('Microsoft Visual C++ 2013 Redistributable (x64) - 12.0.30501', 'Microsoft Corporation')]
    assert (vc64['how'], vc64['winget_id']) == ('upgrade-code', 'Microsoft.VCRedist.2013.x64')
    vc86 = out[('Microsoft Visual C++ 2013 Redistributable (x86) - 12.0.30501', 'Microsoft Corporation')]
    assert vc86['winget_id'] == 'Microsoft.VCRedist.2013.x86', 'the architecture picks between same-publisher ids'
    assert out[('Google Chrome', 'Google LLC')]['status'] == 'current'
    amb = out[('Notepad++ (64-bit x64)', 'Somebody Else')]
    assert amb['how'] == 'ambiguous' and amb['status'] == 'unknown', 'no publisher match: not guessed'
    assert out[('Line of business app', None)]['status'] == 'unknown'


# ----------------------------------------------------------------------------------------------- Linux
def _deb(name, ver, src=None, srcver=None, arch='amd64'):
    return {'name': name, 'version': ver, 'arch': arch, 'source': src or name, 'source_version': srcver or ver}


def _ubuntu():
    return {'kind': 'linux', 'package_manager': 'dpkg', 'os': {'ID': 'ubuntu', 'VERSION_ID': '24.04'},
            'kernels': ['6.8.0-149-generic', '6.8.0-155-generic'],
            'packages': [_deb('libarchive13t64', '3.7.2-2ubuntu0.1', 'libarchive'),
                         _deb('libarchive-tools', '3.7.2-2ubuntu0.1', 'libarchive'),
                         _deb('linux-headers-6.8.0-155', '6.8.0-155.155', 'linux', arch='all'),
                         _deb('linux-libc-dev', '6.8.0-155.155', 'linux'),
                         _deb('linux-image-6.8.0-155-generic', '6.8.0-155.155', 'linux-signed', '6.8.0-155.155'),
                         _deb('linux-modules-6.8.0-155-generic', '6.8.0-155.155', 'linux'),
                         _deb('linux-modules-6.8.0-149-generic', '6.8.0-149.149', 'linux'),
                         _deb('linux-image-6.8.0-149-generic', '6.8.0-149.149', 'linux-signed', '6.8.0-149.149'),
                         _deb('adduser', '3.137ubuntu1', arch='all')]}


def test_split_kernels_keeps_the_newest_only():
    pkgs, older, newest = matching.split_kernels(_ubuntu())
    assert newest == '6.8.0-155-generic' and older == ['6.8.0-149-generic']
    assert not any('149' in p['name'] for p in pkgs) and any('155' in p['name'] for p in pkgs)
    rpm = {'package_manager': 'rpm', 'kernels': ['0:5.14.0-362.el9', '0:5.14.0-427.el9'],
           'packages': [{'name': 'kernel-core', 'version': '0:5.14.0-362.el9'}, {'name': 'kernel-core', 'version': '0:5.14.0-427.el9'},
                        {'name': 'kernel-modules', 'version': '0:5.14.0-362.el9'}, {'name': 'bash', 'version': '0:5.1-6.el9'}]}
    pkgs, older, _ = matching.split_kernels(rpm)
    assert [p['version'] for p in pkgs if p['name'].startswith('kernel')] == ['0:5.14.0-427.el9'] and older == ['0:5.14.0-362.el9']


def test_sbom_one_component_per_source_package_never_a_header_package():
    pkgs, _, _ = matching.split_kernels(_ubuntu())
    bom, distro = matching.sbom(_ubuntu(), pkgs)
    assert distro == 'ubuntu:24.04'
    names = {c['name'] for c in bom['components'][1:]}
    assert names == {'libarchive-tools', 'linux-modules-6.8.0-155-generic', 'linux-image-6.8.0-155-generic', 'adduser'}
    purl = next(c['purl'] for c in bom['components'] if c['name'] == 'linux-modules-6.8.0-155-generic')
    assert purl == ('pkg:deb/ubuntu/linux-modules-6.8.0-155-generic@6.8.0-155.155?arch=amd64&distro=ubuntu-24.04'
                    '&upstream=linux%406.8.0-155.155')
    assert 'upstream' not in next(c['purl'] for c in bom['components'] if c['name'] == 'adduser')


def test_sbom_rpm_epoch_and_source_rpm():
    sysinfo = {'package_manager': 'rpm', 'os': {'ID': 'rhel', 'VERSION_ID': '9.4'},
               'packages': [{'name': 'openssl-libs', 'version': '1:3.0.7-27.el9', 'arch': 'x86_64', 'source': 'openssl',
                             'source_version': '1:3.0.7-27.el9'}]}
    bom, distro = matching.sbom(sysinfo, sysinfo['packages'])
    assert distro == 'rhel:9.4'
    assert bom['components'][1]['purl'] == ('pkg:rpm/rhel/openssl-libs@3.0.7-27.el9?arch=x86_64&distro=rhel-9.4&epoch=1'
                                            '&upstream=openssl-3.0.7-27.el9.src.rpm')


def _grype_out():
    def m(cve, src, ver, state, fixed, sev, name=None, epss=None):
        return {'vulnerability': {'id': cve, 'severity': sev, 'fix': {'state': state, 'versions': fixed},
                                  'epss': [{'cve': cve, 'epss': epss, 'percentile': 0.9}] if epss else []},
                'artifact': {'name': name or src, 'version': ver, 'upstreams': [{'name': src, 'version': ver}]},
                'relatedVulnerabilities': []}
    return {'matches': [
        m('CVE-2026-17591', 'libarchive', '3.7.2-2ubuntu0.1', 'fixed', ['3.7.2-2ubuntu0.5'], 'High', 'libarchive-tools', 0.2),
        m('CVE-2026-17591', 'libarchive', '3.7.2-2ubuntu0.1', 'fixed', ['3.7.2-2ubuntu0.5'], 'Medium', 'libarchive13t64'),
        m('CVE-2026-1', 'linux', '6.8.0-155.155', 'fixed', ['6.8.0-160.160'], 'Critical'),
        m('CVE-2026-2', 'linux', '6.8.0-155.155', 'not-fixed', [], 'Medium'),
        m('CVE-2026-3', 'linux', '6.8.0-155.155', 'wont-fix', [], 'High'),
        m('CVE-2026-1', 'linux', '6.8.0-155.155', 'not-fixed', [], 'Critical'),
        {'vulnerability': {'id': 'RHSA-2026:1', 'severity': 'Important', 'fix': {'state': 'fixed', 'versions': ['2']}},
         'artifact': {'name': 'bash', 'version': '1'}, 'relatedVulnerabilities': [{'id': 'CVE-2026-9'}, {'id': 'CVE-2026-10'}]},
    ]}


def test_grype_findings():
    found, nofix = matching.grype_findings(_grype_out())
    f = found[('libarchive', 'CVE-2026-17591')]
    assert (f['installed'], f['fixed'], f['severity'], f['epss']) == ('3.7.2-2ubuntu0.1', '3.7.2-2ubuntu0.5', 'high', 0.2)
    assert set(found) == {('libarchive', 'CVE-2026-17591'), ('linux', 'CVE-2026-1'), ('bash', 'CVE-2026-9'), ('bash', 'CVE-2026-10')}
    assert found[('bash', 'CVE-2026-9')]['advisory'] == 'RHSA-2026:1'
    assert found[('bash', 'CVE-2026-9')]['severity'] == 'high', "Red Hat's 'Important'"
    assert nofix['linux']['cves'] == {'CVE-2026-2', 'CVE-2026-3'}, 'a CVE with a fix is not also listed as without one'
    assert nofix['linux']['severity'] == 'high'


def test_enrich_takes_the_kev_name_as_title_when_there_is_none(st):
    kev = {'vulnerabilities': [{'cveID': 'CVE-2026-0030', 'dateAdded': '2026-12-01', 'vulnerabilityName': 'libarchive Heap Overflow Vulnerability'}]}
    sources.refresh_kev(st, get=lambda url, accept='*/*': json.dumps(kev).encode())
    fs = [{'cve': 'CVE-2026-0030', 'title': None}, {'cve': 'CVE-2026-0030', 'title': 'From MSRC'}]
    matching.enrich(st, fs)
    assert [f['title'] for f in fs] == ['libarchive Heap Overflow Vulnerability', 'From MSRC']


def test_match_linux_end_to_end(loaded, tmp_path):
    (tmp_path / 'grype').mkdir()
    seen = {}

    def run(cmd, **kw):
        seen['cmd'] = cmd
        seen['bom'] = json.load(open(cmd[1][len('sbom:'):]))
        seen['env'] = kw['env']
        return subprocess.CompletedProcess(cmd, 0, json.dumps(_grype_out()), '')
    out = matching.match({'systems': [_ubuntu()]}, loaded, str(tmp_path), run=run, today=date(2026, 12, 15))
    assert seen['cmd'][2:] == ['-o', 'json', '--distro', 'ubuntu:24.04']
    assert seen['env']['GRYPE_DB_AUTO_UPDATE'] == 'false' and 'HCM_SECRET_KEY' not in seen['env']
    assert not os.listdir(tmp_path / 'tmp'), 'the SBOM file is removed'
    assert out['systems'][0]['kernel'] == '6.8.0-155-generic'
    assert out['systems'][0]['eol']['status'] == 'security-only'
    keys = [g['key'] for g in out['remediations']]
    assert keys[0] == 'pkg:linux' and 'old-kernels' in keys and 'pkg:libarchive' in keys
    lin = next(g for g in out['remediations'] if g['key'] == 'pkg:linux')
    assert (lin['target'], lin['cves'], lin['severity'], lin['manager']) == ('6.8.0-160.160', 1, 'critical', 'dpkg')
    assert all(f['remediation'] for f in out['findings'])
    assert out['nofix'][0]['package'] == 'linux' and out['nofix'][0]['count'] == 2


def test_match_marks_not_ready_and_carries_on(loaded, tmp_path):
    out = matching.match({'systems': [_ubuntu()]}, loaded, str(tmp_path), run=None)
    assert out['systems'][0]['not_ready'] == 'grype' and 'Grype database' in out['notes'][0]


def test_match_windows_with_kev_and_epss(loaded, tmp_path):
    inv = {'systems': [{'kind': 'windows', 'os': _win(8000), 'apps': [], 'pending_reboot': {'windows_update': True}}]}
    out = matching.match(inv, loaded, str(tmp_path), today=date(2026, 12, 15))
    by = {f['cve']: f for f in out['findings']}
    assert by['CVE-2026-0002']['kev'] and by['CVE-2026-0002']['kev_ransomware']
    assert by['CVE-2026-0001']['epss'] == 0.5 and not by['CVE-2026-0001']['kev']
    g = [g for g in out['remediations'] if g['kind'] == 'windows-update']
    assert g and g[0]['kb'] == 'KB5143581' and g[0]['cves'] == 2 and g[0]['kev'] == 2
    assert out['remediations'][0]['kind'] == 'eol', 'end of life first'
    assert out['systems'][0]['pending_reboot'] is True


# ----------------------------------------------------------------------------------------------- HTTP
@pytest.fixture
def api(tmp_path, monkeypatch):
    sc = server.Scanner(str(tmp_path))
    monkeypatch.setattr(sc, 'refresh_async', lambda names=None: True)
    srv = ThreadingHTTPServer(('127.0.0.1', 0), server.make_handler(sc))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f'http://127.0.0.1:{srv.server_address[1]}', sc
    srv.shutdown()


def _req(url, method='GET', body=None):
    rq = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, method=method,
                                headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(rq, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_http_api(api):
    base, sc = api
    assert _req(base + '/health')[1]['ok']
    code, st = _req(base + '/status')
    assert code == 200 and set(st['missing']) == set(sources.REFRESH_EVERY) and st['data_version'] is None
    assert _req(base + '/refresh', 'POST', {'sources': ['nope']})[0] == 400
    assert _req(base + '/refresh', 'POST', {'sources': ['kev']})[0] == 202
    assert _req(base + '/match', 'POST', {'inventory': 'x'})[0] == 400
    code, out = _req(base + '/match', 'POST', {'inventory': {'systems': []}})
    assert code == 200 and out['findings'] == [] and 'duration_s' in out
    assert _req(base + '/nope')[0] == 404


def test_http_unchecked_leaves_out_what_the_dotnet_rows_cover(api, monkeypatch):
    base, sc = api
    monkeypatch.setattr(server.unchecked, 'recent', lambda *a, **k: [{'cve': 'C-1', 'dotnet_checked': True},
                                                                      {'cve': 'C-2', 'dotnet_checked': False}])
    code, out = _req(base + '/unchecked')
    assert code == 200 and [e['cve'] for e in out['entries']] == ['C-2'] and out['days'] == unchecked.DAYS


# ----------------------------------------------------------------------------------------------- not checked
def test_an_old_kev_table_gets_vendor_and_product(tmp_path):
    path = str(tmp_path / 'old.db')
    with sqlite3.connect(path) as c:
        c.execute('CREATE TABLE kev (cve TEXT PRIMARY KEY, added TEXT, due TEXT, ransomware TEXT, name TEXT)')
    s = store_mod.Store(path)
    kev = {'vulnerabilities': [{'cveID': 'CVE-1', 'dateAdded': '2026-12-09', 'vendorProject': 'Microsoft', 'product': '.NET Framework'}]}
    sources.refresh_kev(s, get=lambda url, accept='*/*': json.dumps(kev).encode())
    with s.connect() as c:
        assert tuple(c.execute('SELECT vendor, product FROM kev').fetchone()) == ('Microsoft', '.NET Framework')


def _grype_db(tmp_path, rows):
    os.makedirs(tmp_path / 'grype' / '6')
    with sqlite3.connect(tmp_path / 'grype' / '6' / 'vulnerability.db') as g:
        g.execute('CREATE TABLE vulnerability_handles (id INTEGER PRIMARY KEY, name TEXT, provider_id TEXT)')
        g.executemany('INSERT INTO vulnerability_handles (name, provider_id) VALUES (?, ?)', rows)


def test_recent_lists_the_kev_entries_no_source_checks(st, tmp_path):
    _load_msrc(st)                                                       # CVE-2026-0001 and -0002 are Windows fixes
    kev = {'vulnerabilities': [
        {'cveID': 'CVE-2026-0001', 'dateAdded': '2026-12-10', 'vendorProject': 'Microsoft', 'product': 'Windows'},
        {'cveID': 'CVE-2026-0010', 'dateAdded': '2026-12-11', 'vendorProject': 'OpenBSD', 'product': 'OpenSSH'},
        {'cveID': 'CVE-2026-0011', 'dateAdded': '2026-12-09', 'vendorProject': 'Microsoft', 'product': '.NET Framework',
         'vulnerabilityName': 'Microsoft .NET Framework Code Injection Vulnerability', 'knownRansomwareCampaignUse': 'Known'},
        {'cveID': 'CVE-2026-0012', 'dateAdded': '2026-12-08', 'vendorProject': 'Apple', 'product': 'iOS'},
        {'cveID': 'CVE-2026-0020', 'dateAdded': '2026-12-08', 'vendorProject': 'Microsoft', 'product': '.NET Framework'},
        {'cveID': 'CVE-2026-0013', 'dateAdded': '2026-12-07', 'vendorProject': 'Fortinet', 'product': 'FortiOS'},
        {'cveID': 'CVE-2025-0014', 'dateAdded': '2025-01-07', 'vendorProject': 'Fortinet', 'product': 'FortiOS'}]}
    sources.refresh_kev(st, get=lambda url, accept='*/*': json.dumps(kev).encode())
    _grype_db(tmp_path, [('CVE-2026-0010', 'ubuntu'), ('CVE-2026-0011', 'nvd'), ('CVE-2026-0013', 'github')])
    unchecked._cache['key'] = None
    out = unchecked.recent(st, str(tmp_path), today=date(2026, 12, 15))
    assert [e['cve'] for e in out] == ['CVE-2026-0011', 'CVE-2026-0020', 'CVE-2026-0013'], 'Windows and distro-checked, iOS and old ones left out'
    assert [e['dotnet_checked'] for e in out] == [False, True, False], 'the .NET Framework rows cover it: only where .NET was not checkable'
    assert out[0]['ransomware'] and out[0]['vendor'] == 'Microsoft' and out[0]['title'].startswith('Microsoft .NET')


def test_recent_without_grype_counts_nothing_as_linux_checked(st, tmp_path):
    kev = {'vulnerabilities': [{'cveID': 'CVE-2026-0010', 'dateAdded': '2026-12-11', 'vendorProject': 'OpenBSD', 'product': 'OpenSSH'}]}
    sources.refresh_kev(st, get=lambda url, accept='*/*': json.dumps(kev).encode())
    unchecked._cache['key'] = None
    assert [e['cve'] for e in unchecked.recent(st, str(tmp_path), today=date(2026, 12, 15))] == ['CVE-2026-0010']


def test_on_system_matches_what_looks_installed():
    E = [{'cve': 'C-NET', 'vendor': 'Microsoft', 'product': '.NET Framework'},
         {'cve': 'C-EXCH', 'vendor': 'Microsoft', 'product': 'Exchange Server'},
         {'cve': 'C-OUTLOOK', 'vendor': 'Microsoft', 'product': 'Office Outlook'},
         {'cve': 'C-PLEX', 'vendor': 'Plex', 'product': 'Media Server'},
         {'cve': 'C-ACRONIS', 'vendor': 'Acronis', 'product': 'Acronis Backup'},
         {'cve': 'C-GEO', 'vendor': 'OSGeo', 'product': 'GeoServer'},
         {'cve': 'C-FORTI', 'vendor': 'Fortinet', 'product': 'FortiOS'}]
    for e in E:
        e['added'] = date.today().isoformat()
    win = {'kind': 'windows', 'products': {'dotnet_framework': {'release': 528449, 'version': '4.8.09032'}},
           'services': [{'name': 'W3SVC', 'start': 2}],
           'apps': [{'name': 'Plex Media Server', 'version': '1.40', 'publisher': 'Plex, Inc.'},
                    {'name': 'Acronis Cyber Backup 15', 'version': '15.0', 'publisher': 'Acronis'},
                    {'name': 'Microsoft Office Professional Plus 2016', 'version': '16.0'}]}
    got = {u['cve']: u['why'] for u in unchecked.on_system(E, win)}
    assert set(got) == {'C-NET', 'C-OUTLOOK', 'C-PLEX', 'C-ACRONIS'}, 'no Exchange installed, FortiOS is an appliance'
    assert got['C-NET'] == {'via': 'dotnet', 'version': '4.8.09032', 'iis': True}
    assert got['C-PLEX']['program'] == 'Plex Media Server'
    wmp = dict(win, apps=[{'name': 'Windows Media Player', 'publisher': 'Microsoft Corporation'}], products={})
    assert unchecked.on_system(E, wmp) == [], 'Plex Media Server is not Windows Media Player'
    win['services'] = [{'name': 'W3SVC', 'start': 4}]
    assert unchecked.on_system(E[:1], win)[0]['why']['iis'] is False, 'a disabled IIS is said so'
    assert unchecked.on_system(E[:1], dict(win, products={})) == [], 'no .NET Framework 4 found: not listed'
    lin = {'kind': 'linux', 'services': ['ssh.service', 'cron.service'], 'packages': [{'name': 'geoserver', 'version': '2.25'}, {'name': 'mono-runtime', 'version': '6.8'}]}
    assert [u['cve'] for u in unchecked.on_system(E, lin)] == ['C-GEO'], 'Microsoft entries never on Linux'
    drupal = [{'cve': 'C-DRUPAL', 'vendor': 'Drupal', 'product': 'Core', 'added': date.today().isoformat()},
              {'cve': 'C-PLEX', 'vendor': 'Plex', 'product': 'Media Server', 'added': date.today().isoformat()}]
    pk = lambda *names: {'kind': 'linux', 'packages': [{'name': n} for n in names]}
    assert unchecked.on_system(drupal, pk('coreutils', 'libplex1')) == [], 'no bare prefix: coreutils is not Drupal Core'
    nx = [{'cve': 'C-NX', 'vendor': 'Nx', 'product': 'Nx Console'}]
    assert unchecked.on_system(drupal + nx, pk('media-types', 'console-setup')) == [], 'a generic word of the product is not the product'
    assert [u['cve'] for u in unchecked.on_system(drupal, pk('drupal', 'plexmediaserver'))] == ['C-DRUPAL', 'C-PLEX']


def test_match_carries_the_unchecked_entries_of_the_vm(loaded, tmp_path, monkeypatch):
    monkeypatch.setattr(matching.unchecked, 'recent', lambda *a, **k: [{'cve': 'C-NET', 'vendor': 'Microsoft', 'product': '.NET Framework', 'added': '2026-12-09'}])
    inv = {'systems': [{'kind': 'windows', 'os': {'CurrentBuild': '14393', 'UBR': 9000, 'ProductName': 'Windows Server 2016 Standard',
                                                  'InstallationType': 'Server'},
                        'products': {'dotnet_framework': {'version': '4.8.04084'}}, 'apps': []}]}
    out = matching.match(inv, loaded, str(tmp_path), today=date(2026, 12, 15))
    assert [u['cve'] for u in out['unchecked']] == ['C-NET']


def test_programs_stay_a_year_while_outdated_the_rest_ninety_days():
    today = date(2026, 12, 15)
    old = [{'cve': 'C-NPP', 'vendor': 'Notepad++', 'product': 'Notepad++', 'added': '2026-02-12'},
           {'cve': 'C-NET', 'vendor': 'Microsoft', 'product': '.NET Framework', 'added': '2026-02-12'},
           {'cve': 'C-NET2', 'vendor': 'Microsoft', 'product': '.NET Framework', 'added': '2026-12-09'}]
    win = {'kind': 'windows', 'products': {'dotnet_framework': {'version': '4.6.01586'}},
           'apps': [{'name': 'Notepad++ (64-bit x64)', 'version': '7.8.8', 'publisher': 'Notepad++ Team'}]}
    st = lambda s: [{'name': 'Notepad++ (64-bit x64)', 'version': '7.8.8', 'status': s}]
    assert [u['cve'] for u in unchecked.on_system(old, win, st('outdated'), today)] == ['C-NPP', 'C-NET2']
    assert [u['cve'] for u in unchecked.on_system(old, win, st('current'), today)] == ['C-NET2'], 'current per winget: gone'
    assert [u['cve'] for u in unchecked.on_system(old, win, st('unknown'), today)] == ['C-NET2'], 'no verdict: 90 days only'
