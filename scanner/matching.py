"""
matching.py — turn one VM's inventory (what the proxy read from its disks) into findings.

  Linux    a CycloneDX SBOM with one component per source package goes through Grype (the distro trackers say
           which source version fixes what); only the newest installed kernel counts, older ones give one
           "old kernels" remediation.
  Windows  the build (10.0.<CurrentBuild>.<UBR>) against MSRC: every CVE whose fix for this product is a later
           revision of the same build.
  apps     third-party Windows apps against the winget index: outdated or current (no CVE matching: winget
           has no vulnerability data).
  EOL      the release cycle of the OS on endoflife.date.

Every finding gets KEV and EPSS, and a remediation: the one action that closes it (install the latest cumulative
update; upgrade source package X to version Y). Findings without a fix are not findings: they are summarised per
package, so the counts show what someone can act on.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
import urllib.parse as up
from datetime import date, timedelta

import sources
import unchecked

SEVERITIES = ('critical', 'high', 'medium', 'low', 'negligible', 'unknown')
_SEV_RANK = {s: i for i, s in enumerate(SEVERITIES)}
# Grype ignores kernel-header packages for kernel CVEs: they must not represent a source package in the SBOM
HEADERS = re.compile(r'^(linux(-.*)?-headers-.*|linux-libc-dev|kernel-headers)$')
KERNEL_PKG = re.compile(r'^(linux-(image|modules|headers|tools|cloud-tools|buildinfo|objects)(-[a-z]+)*-|kernel(-[a-z]+)*$)')
EOL_SOON = timedelta(days=180)
GRYPE_TIMEOUT = 900
_grype_lock = threading.Semaphore(1)        # Grype loads its database into memory: one run at a time
EOL_LINUX = {'ubuntu': 'ubuntu', 'debian': 'debian', 'rhel': 'rhel', 'rocky': 'rocky-linux', 'almalinux': 'almalinux',
             'alpine': 'alpine-linux', 'centos': 'centos', 'ol': 'oracle-linux', 'sles': 'sles', 'sled': 'sles',
             'opensuse-leap': 'opensuse', 'amzn': 'amazon-linux'}
PURL_TYPE = {'dpkg': 'deb', 'rpm': 'rpm', 'apk': 'apk'}


class NotReady(Exception):
    """A source the inventory needs has not been downloaded yet."""


def severity(s) -> str:
    s = (s or '').strip().lower()
    return s if s in _SEV_RANK else ('medium' if s == 'moderate' else 'high' if s == 'important' else 'unknown')


def worst(a: str, b: str) -> str:
    return a if _SEV_RANK.get(a, 9) <= _SEV_RANK.get(b, 9) else b


def vkey(v) -> tuple:
    """Loose version order for display versions and winget versions: numeric parts numerically."""
    return tuple((0, int(x), '') if x.isdigit() else (1, 0, x) for x in re.split(r'[.\-+_~: ]', str(v or '')) if x != '')


# ------------------------------------------------------------------------------------------- Linux
def _kernel_base(release: str) -> str:
    m = re.match(r'^(\d+\.\d+\.\d+-\d+)', release or '')
    return m.group(1) if m else (release or '')


def split_kernels(system: dict) -> tuple[list[dict], list[str], str | None]:
    """(packages without the older kernels, the older kernel releases, the newest kernel)."""
    pkgs = system.get('packages') or []
    kernels = sorted(set(system.get('kernels') or []), key=vkey)
    if len(kernels) < 2:
        return pkgs, [], kernels[-1] if kernels else None
    newest, older = kernels[-1], kernels[:-1]
    if system.get('package_manager') == 'rpm':
        old = set(older)
        keep = [p for p in pkgs if not (KERNEL_PKG.match(p['name']) and p.get('version') in old)]
    else:
        bases = {_kernel_base(k) for k in older} - {_kernel_base(newest)}
        pat = re.compile('-(%s)(-|$)' % '|'.join(re.escape(b) for b in bases)) if bases else None
        keep = [p for p in pkgs if not (pat and pat.search(p['name']))]
    return keep, older, newest


def sbom(system: dict, packages: list[dict]) -> tuple[dict, str]:
    """One component per (source, source version): Grype matches on the source package, so the binary packages
    of one source would only repeat the same findings."""
    osr = system.get('os') or {}
    os_id, ver = (osr.get('ID') or '').lower(), osr.get('VERSION_ID') or ''
    ptype = PURL_TYPE.get(system.get('package_manager'))
    if not os_id or not ptype:
        raise ValueError('unknown distribution or package manager')
    groups: dict[tuple, list[dict]] = {}
    for p in packages:
        if p.get('name') and p.get('version'):
            groups.setdefault((p.get('source') or p['name'], p.get('source_version') or p['version']), []).append(p)
    comps = []
    for (src, src_ver), members in sorted(groups.items()):
        cands = [p for p in members if not HEADERS.match(p['name'])]
        if not cands:
            continue
        rep = sorted(cands, key=lambda p: (p.get('arch') in (None, 'all', 'noarch'), p['name']))[0]
        q = {'arch': rep.get('arch') or 'all', 'distro': f'{os_id}-{ver}'}
        version = rep['version']
        if ptype == 'rpm':
            m = re.match(r'^(\d+):(.*)$', version)
            if m:
                q['epoch'], version = m.group(1), m.group(2)
            q['upstream'] = src + '-' + re.sub(r'^\d+:', '', src_ver) + '.src.rpm'
        elif src != rep['name'] or src_ver != rep['version']:
            q['upstream'] = f'{src}@{src_ver}'
        purl = (f"pkg:{ptype}/{up.quote(os_id)}/{up.quote(rep['name'])}@{up.quote(version)}?"
                + '&'.join(f'{k}={up.quote(str(v), safe="")}' for k, v in q.items()))
        comps.append({'type': 'library', 'name': rep['name'], 'version': rep['version'], 'purl': purl, 'bom-ref': purl})
    bom = {'bomFormat': 'CycloneDX', 'specVersion': '1.5', 'version': 1,
           'metadata': {'component': {'type': 'operating-system', 'name': os_id, 'version': ver}},
           'components': [{'type': 'operating-system', 'name': os_id, 'version': ver, 'bom-ref': 'os'}] + comps}
    return bom, f'{os_id}:{ver}'


def run_grype(bom: dict, distro: str, data_dir: str, run=subprocess.run) -> dict:
    if not os.path.isdir(os.path.join(data_dir, 'grype')):
        raise NotReady('the Grype database has not been downloaded yet')
    tmp_dir = os.path.join(data_dir, 'tmp')
    os.makedirs(tmp_dir, exist_ok=True)
    fd, path = tempfile.mkstemp(suffix='.cdx.json', dir=tmp_dir)
    try:
        with os.fdopen(fd, 'w') as fh:
            json.dump(bom, fh)
        with _grype_lock:
            r = run(['grype', f'sbom:{path}', '-o', 'json', '--distro', distro], capture_output=True, text=True,
                    timeout=GRYPE_TIMEOUT, env=sources.grype_env(data_dir))
        if r.returncode != 0:
            raise RuntimeError(' '.join((r.stderr or 'grype failed').split())[-300:])
        return json.loads(r.stdout)
    finally:
        os.unlink(path)


def _upstream(artifact: dict) -> tuple[str, str]:
    ups = artifact.get('upstreams') or []
    if ups and ups[0].get('name'):
        return ups[0]['name'], ups[0].get('version') or artifact.get('version')
    return artifact.get('name'), artifact.get('version')


def grype_findings(result: dict) -> tuple[dict, dict]:
    """Grype's matches -> ({(source, cve): finding}, {source: no-fix summary})."""
    found, nofix = {}, {}
    for m in result.get('matches') or []:
        v, art = m.get('vulnerability') or {}, m.get('artifact') or {}
        src, inst = _upstream(art)
        ids = [v['id']] if str(v.get('id', '')).startswith('CVE-') else \
            [r['id'] for r in m.get('relatedVulnerabilities') or [] if str(r.get('id', '')).startswith('CVE-')] or [v.get('id')]
        sev = severity(v.get('severity'))
        epss = {e.get('cve'): e for e in v.get('epss') or []}
        fix = v.get('fix') or {}
        fixed = sorted(fix.get('versions') or [], key=vkey)
        for cve in filter(None, ids):
            if fix.get('state') == 'fixed' and fixed:
                f = found.setdefault((src, cve), {'cve': cve, 'package': src, 'installed': inst, 'fixed': fixed[-1],
                                                  'severity': sev, 'source': 'grype', 'advisory': v.get('id') if v.get('id') != cve else None})
                f['severity'] = worst(f['severity'], sev)
                if vkey(fixed[-1]) > vkey(f['fixed']):
                    f['fixed'] = fixed[-1]
                if cve in epss:
                    f['epss'], f['epss_pct'] = epss[cve].get('epss'), epss[cve].get('percentile')
            else:
                n = nofix.setdefault(src, {'package': src, 'installed': inst, 'cves': {}, 'state': fix.get('state') or 'unknown'})
                n['cves'][cve] = worst(n['cves'].get(cve, 'unknown'), sev)
    # a CVE with a fix for the package is not also "no fix" for it
    for (src, cve) in found:
        if src in nofix:
            nofix[src]['cves'].pop(cve, None)
    out = {}
    for k, n in nofix.items():
        if n['cves']:
            sevs = list(n['cves'].values())
            n['severity'] = min(sevs, key=lambda x: _SEV_RANK.get(x, 9))
            n['by_severity'] = {x: sevs.count(x) for x in SEVERITIES if x in sevs}
            n['cves'] = set(n['cves'])
            out[k] = n
    return found, out


# ------------------------------------------------------------------------------------------- Windows
def _windows_products(rows: list, os_: dict) -> list:
    name = os_.get('ProductName') or ''
    server = 'Server' in name or (os_.get('InstallationType') or '').startswith('Server')
    core = os_.get('InstallationType') == 'Server Core'
    out = [r for r in rows if ('Server' in r['product']) == server
           and ('Server Core installation' in r['product']) == (core and server)]
    if not server:
        x64 = [r for r in out if 'x64-based' in r['product']]
        out = x64 or out
    return out


def windows_findings(store, os_: dict) -> tuple[dict, dict | None]:
    build, ubr = os_.get('CurrentBuild'), os_.get('UBR')
    if not str(build or '').isdigit() or not isinstance(ubr, int):
        return {}, None
    fam = f'10.0.{build}'
    with store.connect() as c:
        # the first download fills month by month: until it completed once, a match would miss the newer months
        if not c.execute("SELECT 1 FROM sources WHERE name = 'msrc' AND refreshed IS NOT NULL").fetchone():
            raise NotReady('the MSRC data has not been downloaded yet')
        rows = _windows_products(c.execute('SELECT * FROM msrc WHERE build = ?', (fam,)).fetchall(), os_)
    by_cve: dict[str, dict] = {}
    for r in rows:
        f = by_cve.get(r['cve'])
        if f is None or r['fixed_ubr'] > f['_ubr']:
            by_cve[r['cve']] = {'cve': r['cve'], 'package': 'Windows', 'installed': f'{fam}.{ubr}',
                                'fixed': f"{fam}.{r['fixed_ubr']}", '_ubr': r['fixed_ubr'], 'kb': r['kb'],
                                'severity': severity(r['severity']), 'cvss': r['cvss'], 'title': r['title'],
                                'exploited': bool(r['exploited']), 'source': 'msrc'}
    found = {('Windows', k): f for k, f in by_cve.items() if f['_ubr'] > ubr}
    latest = max(rows, key=lambda r: r['fixed_ubr'], default=None)
    cu = None
    if latest and latest['fixed_ubr'] > ubr:
        cu = {'build': f"{fam}.{latest['fixed_ubr']}", 'kb': latest['kb'], 'month': latest['doc']}
    for f in found.values():
        f.pop('_ubr')
    return found, cu


# ------------------------------------------------------------------------------------------- .NET Framework
DOTNET_PRODUCT = '.NET Framework'
# the first 4.x release key of each line MSRC ships updates for; anything lower is out of support
_DOTNET_FAMILIES = ((533320, '4.8.1'), (528040, '4.8'), (394802, '4.6.2-4.7.2'))
_SERVER_NAME = re.compile(r'^(Windows Server \d{4}(?: R2)?)\b')


def dotnet_installed_family(release) -> str | None:
    """'4.8.1', '4.8', '4.6.2-4.7.2', 'unsupported' (4.6.1 and older), or None (no 4.x)."""
    if not isinstance(release, int):
        return None
    return next((fam for first, fam in _DOTNET_FAMILIES if release >= first), 'unsupported')


def _ver(s: str) -> tuple:
    return tuple(int(n) for n in re.findall(r'\d+', s or ''))


def _os_fits(os_name: str, names: set[str]) -> bool:
    """MSRC writes the same Windows two ways: 'Windows 10 version 1809' and 'Windows 10 Version 1809 for x64-based
    Systems'. 'Windows Server 2012' must not take 'Windows Server 2012 R2'."""
    o = os_name.lower()
    return any(n == o or n.startswith(o + ' for ') or n.startswith(o + ' (') or o.startswith(n + ' for ') for n in names)


def dotnet_findings(store, system: dict) -> tuple[dict, dict | None, str | None]:
    """(findings, update to install, why not checked). Matched against the file versions the proxy read: the
    registry's version does not change with security updates. 'why not checked' is None when checked (or no
    .NET Framework), else 'proxy' (no file versions: a proxy before 0.7.1), 'unsupported' or 'os'."""
    products = system.get('products') or {}
    dn, files = products.get('dotnet_framework'), products.get('dotnet_files') or {}
    if not dn:
        return {}, None, None
    fam = dotnet_installed_family(dn.get('release'))
    if fam == 'unsupported':
        return {}, None, 'unsupported'
    if not files:
        return {}, None, 'proxy'
    osr = system.get('os') or {}
    build, ubr = str(osr.get('CurrentBuild') or ''), osr.get('UBR')
    with store.connect() as c:
        if c.execute('SELECT 1 FROM msrc_docs WHERE dotnet = 0 LIMIT 1').fetchone():
            raise NotReady('the .NET Framework fixes are still being read from the MSRC documents')
        names = {r['product'].lower() for r in _windows_products(
            c.execute('SELECT DISTINCT product FROM msrc WHERE build = ?', (f'10.0.{build}',)).fetchall(), osr)}
        rows = [dict(r) for r in c.execute('SELECT * FROM msrc_dotnet')]
    m = _SERVER_NAME.match(osr.get('ProductName') or '')
    if m:
        names.add(m.group(1).lower())
    rows = [r for r in rows if _os_fits(r['os_name'], names)]
    if not rows:
        return {}, None, 'os'
    v4, v2 = files.get('v4'), files.get('v2') if dn.get('v35') else None
    os_now = (10, 0, int(build), ubr) if build.isdigit() and isinstance(ubr, int) else None
    found, best = {}, None
    for r in rows:
        hit = None
        if r['family'] and r['family'] == fam and r['fixed_v4']:
            fixed = _ver(r['fixed_v4'])
            if fixed[:2] == (10, 0):                       # comes with Windows' own update
                if os_now and fixed[:3] == os_now[:3] and os_now < fixed:
                    hit = (f'10.0.{build}.{ubr}', r['fixed_v4'], fixed)
            elif v4 and _ver(v4)[:3] < fixed[:3]:          # 4.8.04798.02: the build number is what counts
                hit = (v4, r['fixed_v4'], fixed)
        if not hit and r['with_35'] and r['fixed_v2'] and v2 and _ver(v2) < _ver(r['fixed_v2']):
            hit = (v2, r['fixed_v2'], (0,) + _ver(r['fixed_v2']))
        if not hit:
            continue
        f = found.get((DOTNET_PRODUCT, r['cve']))
        if f is None or hit[2] > f['_rank']:
            found[(DOTNET_PRODUCT, r['cve'])] = {
                'cve': r['cve'], 'package': DOTNET_PRODUCT, 'installed': hit[0], 'fixed': hit[1], '_rank': hit[2],
                'kb': r['kb'], 'severity': severity(r['severity']), 'cvss': r['cvss'], 'title': r['title'],
                'exploited': bool(r['exploited']), 'source': 'msrc-dotnet'}
        key = (hit[2], r['doc'] or '')
        if best is None or key > best[0]:
            best = (key, {'target': hit[1], 'kb': r['kb'], 'month': r['doc'], 'family': fam, 'installed': hit[0]})
    for f in found.values():
        f.pop('_rank')
    upd = best[1] if best else None
    if upd and upd['kb']:
        with store.connect() as c:                      # Windows 10 1607 / Server 2016: .NET comes with Windows' update
            upd['with_windows'] = c.execute('SELECT 1 FROM msrc WHERE kb = ? AND build = ? LIMIT 1',
                                            (upd['kb'], f'10.0.{build}')).fetchone() is not None
    return found, upd, None


# ------------------------------------------------------------------------------------------- winget
_CORP = re.compile(r'(incorporated|inc|corporation|corp|llc|ltd|limited|gmbh|co|company|bv|ag|sa|srl|ab|oy|plc)$')


def norm_name(name: str) -> str:
    n = (name or '').lower()
    n = re.sub(r'\((?:[^)]*(?:bit|x64|x86|arm64)[^)]*)\)', ' ', n)
    n = re.sub(r'\b(release|version|x64|x86|amd64|arm64|64-bit|32-bit|bit)\b', ' ', n)
    n = re.sub(r'\b\d+(\.\d+)+\b', ' ', n)
    n = re.sub(r'\s-\s.*$', '', n)                         # "Visual C++ 2013 Redistributable (x64) - 12.0.30501"
    return re.sub(r'[^0-9a-z\u0080-￿]', '', n)


def norm_publisher(pub: str) -> str:
    n = re.sub(r'[^0-9a-z\u0080-￿]', '', (pub or '').lower())
    for _ in range(2):
        n2 = _CORP.sub('', n)
        n = n2 if n2 else n
    return n


class Winget:
    """Read-only lookups in the winget source index (Public/index.db)."""

    def __init__(self, path: str):
        if not os.path.isfile(path):
            raise NotReady('the winget index has not been downloaded yet')
        self.db = sqlite3.connect(f'file:{path}?mode=ro', uri=True, check_same_thread=False)

    def close(self):
        self.db.close()

    def _manifests(self, sql: str, arg: str) -> list[dict]:
        rows = self.db.execute(
            'SELECT ids.id, versions.version, np.norm_publisher FROM manifest '
            'JOIN ids ON ids.rowid = manifest.id JOIN versions ON versions.rowid = manifest.version '
            'LEFT JOIN norm_publishers_map pm ON pm.manifest = manifest.rowid '
            'LEFT JOIN norm_publishers np ON np.rowid = pm.norm_publisher '
            f'WHERE manifest.rowid IN ({sql})', (arg,)).fetchall()
        return [{'id': i, 'version': v, 'publisher': p} for i, v, p in rows]

    def latest(self, pid: str) -> str | None:
        vers = [v for (v,) in self.db.execute(
            'SELECT versions.version FROM manifest JOIN ids ON ids.rowid = manifest.id '
            'JOIN versions ON versions.rowid = manifest.version WHERE ids.id = ?', (pid,))]
        return max(vers, key=vkey) if vers else None

    def lookup(self, app: dict) -> tuple[str, list[str]]:
        """(how, winget ids) for one installed app: upgrade code, product code, then name (+ publisher)."""
        if app.get('upgrade_code'):
            m = self._manifests('SELECT manifest FROM upgradecodes_map JOIN upgradecodes ON upgradecodes.rowid = '
                                'upgradecodes_map.upgradecode WHERE lower(upgradecodes.upgradecode) = lower(?)', app['upgrade_code'])
            if m:
                return 'upgrade-code', sorted({x['id'] for x in m})
        if str(app.get('key') or '').startswith('{'):
            m = self._manifests('SELECT manifest FROM productcodes_map JOIN productcodes ON productcodes.rowid = '
                                'productcodes_map.productcode WHERE lower(productcodes.productcode) = lower(?)', app['key'])
            if m:
                return 'product-code', sorted({x['id'] for x in m})
        nn = norm_name(app.get('name'))
        if not nn:
            return 'none', []
        m = self._manifests('SELECT manifest FROM norm_names_map JOIN norm_names ON norm_names.rowid = '
                            'norm_names_map.norm_name WHERE norm_names.norm_name = ?', nn)
        ids = sorted({x['id'] for x in m})
        if len(ids) > 1:
            pub = norm_publisher(app.get('publisher'))
            same = sorted({x['id'] for x in m if pub and x['publisher'] and
                           (x['publisher'] == pub or x['publisher'].startswith(pub) or pub.startswith(x['publisher']))})
            if not same:
                return 'ambiguous', ids
            ids = same
        if len(ids) > 1:                                        # the same product per architecture or installer type
            arch = 'x86' if re.search(r'x86|32-bit', app.get('name') or '', re.I) or app.get('scope') == 'machine-32' else 'x64'
            pick = [i for i in ids if i.lower().endswith('.' + arch)]
            ids = pick or ids
        return ('name' if ids else 'none'), ids


def app_status(wg: Winget, apps: list[dict]) -> list[dict]:
    out, seen = [], set()
    for a in apps:
        key = (a.get('name'), a.get('version'), a.get('profile'))
        if key in seen:
            continue
        seen.add(key)
        how, ids = wg.lookup(a)
        row = {'name': a.get('name'), 'version': a.get('version'), 'publisher': a.get('publisher'),
               'scope': a.get('scope'), 'profile': a.get('profile'), 'how': how, 'winget_id': None, 'latest': None,
               'status': 'unknown'}
        if ids and how != 'ambiguous':
            lat = {i: wg.latest(i) for i in ids[:4]}
            best = max(lat, key=lambda i: vkey(lat[i]))
            row.update(winget_id=best, latest=lat[best])
            if a.get('version') and lat[best]:
                row['status'] = 'outdated' if vkey(a['version']) < vkey(lat[best]) else 'current'
        elif how == 'ambiguous':
            row['candidates'] = ids[:5]
        out.append(row)
    return out


# ------------------------------------------------------------------------------------------- end of life
def _date(s):
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def eol_status(store, system: dict, today: date | None = None) -> dict | None:
    today = today or date.today()
    osr = system.get('os') or {}
    with store.connect() as c:
        if system.get('kind') == 'windows':
            build = osr.get('CurrentBuild')
            if not str(build or '').isdigit():
                return None
            server = 'Server' in (osr.get('ProductName') or '') or (osr.get('InstallationType') or '').startswith('Server')
            product = 'windows-server' if server else 'windows'
            rows = [dict(r) for r in c.execute('SELECT * FROM eol WHERE product = ?', (product,))
                    if (r['latest'] or '').split('.')[:3] == ['10', '0', str(build)]]
            if not server:
                ed = osr.get('EditionID') or ''
                suffix = ('-iot-lts' if ed.startswith('IoTEnterpriseS') else '-e-lts' if ed.endswith('EnterpriseS')
                          else '-e' if ed.startswith(('Enterprise', 'Education', 'IoTEnterprise')) else '-w')
                rows = [r for r in rows if r['cycle'].endswith(suffix)] or [r for r in rows if not re.search(r'-(e|w|lts)$', r['cycle'])] or rows
            else:
                rows = sorted(rows, key=lambda r: not r['lts'])
        else:
            product = EOL_LINUX.get((osr.get('ID') or '').lower())
            ver = osr.get('VERSION_ID') or ''
            if not product or not ver:
                return None
            cycles = {r['cycle']: dict(r) for r in c.execute('SELECT * FROM eol WHERE product = ?', (product,))}
            parts = ver.split('.')
            rows = [cycles[k] for k in (ver, '.'.join(parts[:2]), parts[0]) if k in cycles][:1]
    if not rows:
        return None
    r = rows[0]
    eol, support, ext = _date(r['eol']), _date(r['support']), _date(r['extended'])
    if eol and eol <= today:
        status = 'eol'
    elif eol and eol - today <= EOL_SOON:
        status = 'eol-soon'
    elif support and support <= today:
        status = 'security-only'
    else:
        status = 'supported'
    return {'product': product, 'cycle': r['cycle'], 'label': r['label'], 'eol': eol.isoformat() if eol else None,
            'support': support.isoformat() if support else None,
            'extended': ext.isoformat() if ext and (not eol or ext > eol) else None, 'status': status}


# ------------------------------------------------------------------------------------------- enrichment + grouping
def enrich(store, findings: list[dict]) -> None:
    cves = sorted({f['cve'] for f in findings})
    kev, epss = {}, {}
    with store.connect() as c:
        for i in range(0, len(cves), 500):
            chunk = cves[i:i + 500]
            marks = ','.join('?' * len(chunk))
            kev.update({r['cve']: dict(r) for r in c.execute(f'SELECT * FROM kev WHERE cve IN ({marks})', chunk)})
            epss.update({r['cve']: dict(r) for r in c.execute(f'SELECT * FROM epss WHERE cve IN ({marks})', chunk)})
    for f in findings:
        k = kev.get(f['cve'])
        f['kev'] = bool(k)
        if k:
            f['kev_added'], f['kev_ransomware'] = k['added'], k['ransomware'] == 'Known'
            if not f.get('title') and k.get('name'):
                f['title'] = k['name']                  # Linux findings have none; CISA's name says what it is
        e = epss.get(f['cve'])
        if e:
            f['epss'], f['epss_pct'] = e['score'], e['percentile']
        f.setdefault('epss', None)
        f.setdefault('epss_pct', None)


def remediations(findings: list[dict], cu: dict | None, older_kernels: list[str], eol: dict | None,
                 apps: list[dict], pkg_manager: str | None, dotnet: dict | None = None,
                 dotnet_state: dict | None = None) -> list[dict]:
    groups: dict[str, dict] = {}
    for f in findings:
        if f['source'] == 'msrc':
            key = 'windows-cu'
            g = groups.setdefault(key, {'key': key, 'kind': 'windows-update', 'target': (cu or {}).get('build'),
                                        'kb': (cu or {}).get('kb'), 'month': (cu or {}).get('month')})
        elif f['source'] == 'msrc-dotnet':
            key = 'dotnet'
            g = groups.setdefault(key, {'key': key, 'kind': 'dotnet-update', **{k: (dotnet or {}).get(k) for k in
                                                                                  ('target', 'kb', 'month', 'family', 'installed', 'with_windows')}})
        else:
            key = f"pkg:{f['package']}"
            g = groups.setdefault(key, {'key': key, 'kind': 'package', 'package': f['package'], 'installed': f['installed'],
                                        'target': f['fixed'], 'manager': pkg_manager})
            if vkey(f['fixed']) > vkey(g['target']):
                g['target'] = f['fixed']
        f['remediation'] = key
        g['cves'] = g.get('cves', 0) + 1
        g['severity'] = worst(g.get('severity', 'unknown'), f['severity'])
        g['kev'] = g.get('kev', 0) + int(f.get('kev') or f.get('exploited') or False)
        g['epss_max'] = max(g.get('epss_max') or 0, f.get('epss') or 0)
    if older_kernels:
        groups['old-kernels'] = {'key': 'old-kernels', 'kind': 'old-kernels', 'kernels': older_kernels, 'cves': 0,
                                 'severity': 'low', 'kev': 0, 'epss_max': 0}
    outdated = [a for a in apps if a['status'] == 'outdated']
    for a in outdated:
        key = f"app:{a['winget_id']}"
        groups.setdefault(key, {'key': key, 'kind': 'app', 'app': a['name'], 'installed': a['version'],
                                'target': a['latest'], 'winget_id': a['winget_id'], 'cves': 0, 'severity': 'unknown',
                                'kev': 0, 'epss_max': 0})
    if dotnet_state and dotnet_state.get('state') == 'unsupported':
        groups['dotnet-eol'] = {'key': 'dotnet-eol', 'kind': 'dotnet-eol', 'version': dotnet_state.get('version'),
                                'cves': 0, 'severity': 'high', 'kev': 0, 'epss_max': 0}
    if eol and eol['status'] in ('eol', 'eol-soon'):
        groups['eol'] = {'key': 'eol', 'kind': 'eol', **{k: eol[k] for k in ('product', 'cycle', 'eol', 'extended', 'status')},
                         'cves': 0, 'severity': 'critical' if eol['status'] == 'eol' else 'medium', 'kev': 0, 'epss_max': 0}

    def order(g):
        return (g['kind'] not in ('eol', 'dotnet-eol'), -g['kev'], _SEV_RANK.get(g['severity'], 9), -g['cves'], g['key'])
    return sorted(groups.values(), key=order)


# ------------------------------------------------------------------------------------------- one inventory
def match(inventory: dict, store, data_dir: str, run=subprocess.run, today: date | None = None) -> dict:
    """Findings for one VM. Each system on its disks is matched; usually there is one."""
    findings, nofix, remeds, apps, notes, systems, unchecked_out = [], [], [], [], [], [], []
    wg = None
    try:
        recent_kev = unchecked.recent(store, data_dir, days=unchecked.PROGRAM_DAYS, today=today)
    except sqlite3.Error as e:
        recent_kev = []
        notes.append(f'known-exploited check failed: {e}')
    try:
        for system in inventory.get('systems') or []:
            sysout = {'kind': system.get('kind'), 'os': system.get('os') or {}}
            cu, older, eol, net_cu, net_state = None, [], None, None, None
            sys_findings, sys_apps = {}, []
            try:
                eol = eol_status(store, system, today)
            except sqlite3.Error as e:
                notes.append(f'end-of-life lookup failed: {e}')
            if system.get('kind') == 'linux':
                pkgs, older, newest = split_kernels(system)
                sysout['kernel'] = newest
                if pkgs:
                    try:
                        bom, distro = sbom(system, pkgs)
                        sys_findings, nf = grype_findings(run_grype(bom, distro, data_dir, run))
                        nofix += [{**n, 'cves': sorted(n['cves']), 'count': len(n['cves'])} for n in nf.values()]
                    except NotReady as e:
                        notes.append(f'packages not matched: {e}')
                        sysout['not_ready'] = 'grype'
                    except (ValueError, RuntimeError, subprocess.TimeoutExpired, OSError) as e:
                        notes.append(f'packages not matched: {e}')
                        sysout['error'] = str(e)[:300]
            elif system.get('kind') == 'windows':
                osr = system.get('os') or {}
                try:
                    sys_findings, cu = windows_findings(store, osr)
                except NotReady as e:
                    notes.append(f'Windows not matched: {e}')
                    sysout['not_ready'] = 'msrc'
                dn = (system.get('products') or {}).get('dotnet_framework')
                if dn:
                    try:
                        net, net_cu, why = dotnet_findings(store, system)
                        sys_findings.update(net)
                    except NotReady as e:
                        notes.append(f'.NET Framework not matched: {e}')
                        sysout['not_ready'] = 'msrc'
                        why = 'not_ready'
                    except (sqlite3.Error, ValueError, TypeError) as e:
                        notes.append(f'.NET Framework not matched: {e}')
                        why = 'error'
                    net_state = {'state': why or 'checked', 'version': dn.get('version'),
                                 'family': dotnet_installed_family(dn.get('release')),
                                 'files': (system.get('products') or {}).get('dotnet_files')}
                    if why == 'proxy':
                        notes.append('.NET Framework not checked: the proxy that read this VM is older than 0.7.1')
                    elif why == 'os':
                        notes.append('.NET Framework not checked: MSRC lists no .NET Framework fixes for this Windows version')
                    sysout['dotnet'] = net_state
                if system.get('apps'):
                    try:
                        wg = wg or Winget(os.path.join(data_dir, 'winget', 'index.db'))
                        sys_apps = app_status(wg, system['apps'])
                    except NotReady as e:
                        notes.append(f'apps not matched: {e}')
                sysout['pending_reboot'] = any((system.get('pending_reboot') or {}).values())
            fl = list(sys_findings.values())
            enrich(store, fl)
            remeds += remediations(fl, cu, older, eol, sys_apps, system.get('package_manager'), net_cu, net_state)
            findings += fl
            apps += sys_apps
            sysout['eol'] = eol
            sysout['latest_update'] = cu
            try:
                net_checked = bool(net_state) and net_state['state'] == 'checked'
                for u in unchecked.on_system(recent_kev, system, sys_apps, today, dotnet_checked=net_checked):
                    if u['cve'] not in {x['cve'] for x in unchecked_out}:
                        unchecked_out.append(u)
            except (AttributeError, TypeError, ValueError) as e:      # a side list: never worth the whole match
                notes.append(f'known-exploited check failed: {e}')
            systems.append(sysout)
    finally:
        if wg:
            wg.close()
    nofix.sort(key=lambda n: (_SEV_RANK.get(n['severity'], 9), -n['count']))
    return {'systems': systems, 'findings': sorted(findings, key=lambda f: (_SEV_RANK.get(f['severity'], 9), f['cve'])),
            'nofix': nofix, 'remediations': remeds, 'apps': apps, 'notes': notes, 'sources': source_dates(store),
            'unchecked': unchecked_out}


def source_dates(store) -> dict:
    return {n: {'built': s.get('built'), 'refreshed': s.get('refreshed'), 'error': s.get('error')}
            for n, s in store.sources().items()}
