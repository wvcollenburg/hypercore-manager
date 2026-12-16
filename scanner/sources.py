"""
sources.py — download and condense the vulnerability data (all of kind 'download': nothing about the VMs leaves
the site; the scanner only fetches public files).

  grype   Grype's database (Linux distro trackers: Ubuntu, Debian, Red Hat, SUSE, Alpine, ...); Grype fetches it
  msrc    Microsoft's monthly CVRF documents -> CVE + Windows product + fixed build + KB
  kev     CISA Known Exploited Vulnerabilities
  epss    FIRST/Empirical EPSS scores
  eol     endoflife.date release cycles of the operating systems we recognise
  winget  the winget source index (third-party Windows apps: latest version, product / upgrade codes)

Every refresh is idempotent and records its outcome in the store; a failed refresh keeps the previous data.
"""
from __future__ import annotations

import csv
import gzip
import http.client
import io
import json
import logging
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone

log = logging.getLogger('scanner.sources')

UA = 'hypercore-manager-scanner'
MSRC_INDEX = 'https://api.msrc.microsoft.com/cvrf/v3.0/updates'
MSRC_DOC = 'https://api.msrc.microsoft.com/cvrf/v3.0/cvrf/{id}'
MSRC_YEARS = 6                          # fixes for builds older than this are rare and their OS long out of support
KEV_URL = 'https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json'
EPSS_URL = 'https://epss.empiricalsecurity.com/epss_scores-current.csv.gz'
EOL_URL = 'https://endoflife.date/api/{product}.json'
EOL_PRODUCTS = ('ubuntu', 'debian', 'rhel', 'rocky-linux', 'almalinux', 'alpine-linux', 'centos', 'oracle-linux',
                'sles', 'opensuse', 'amazon-linux', 'windows-server', 'windows')
WINGET_URL = 'https://cdn.winget.microsoft.com/cache/source.msix'
MAX_DOWNLOAD = 256 << 20
_MONTHS = {m: i for i, m in enumerate(('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'), 1)}


def fetch(url: str, accept: str = '*/*', timeout: float = 120, attempts: int = 3, pause: float = 10) -> bytes:
    """One public file; a stalled or failed read is tried again (MSRC's API stalls now and then)."""
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept': accept})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:      # noqa: S310 — fixed https URLs above
                data = r.read(MAX_DOWNLOAD + 1)
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == attempts:
                raise
        except (OSError, http.client.HTTPException):
            if attempt == attempts:
                raise
        else:
            if len(data) > MAX_DOWNLOAD:
                raise ValueError(f'{url}: larger than {MAX_DOWNLOAD >> 20} MiB')
            return data
        time.sleep(pause * attempt)
    raise AssertionError('unreachable')


# ------------------------------------------------------------------------------------------- MSRC
def _doc_month(doc_id: str):
    m = re.fullmatch(r'(\d{4})-([A-Z][a-z]{2})', doc_id or '')
    return (int(m.group(1)), _MONTHS[m.group(2)]) if m and m.group(2) in _MONTHS else None


def _threats(v: dict) -> tuple[dict, set, dict]:
    """Per product id of one CVE: severity, exploited, CVSS base score."""
    severity, exploited, cvss = {}, set(), {}
    for t in v.get('Threats') or []:
        desc = (t.get('Description') or {}).get('Value') or ''
        for pid in t.get('ProductID') or []:
            if t.get('Type') == 3:
                severity[pid] = desc
            elif t.get('Type') == 1 and 'Exploited:Yes' in desc.replace(' ', ''):
                exploited.add(pid)
    for s in v.get('CVSSScoreSets') or []:
        for pid in s.get('ProductID') or []:
            cvss[pid] = s.get('BaseScore')
    return severity, exploited, cvss


def _kb(r: dict) -> str | None:
    kb_raw = ((r.get('Description') or {}).get('Value') or '').strip()
    return f'KB{kb_raw}' if kb_raw.isdigit() else (kb_raw or None)


def parse_msrc(doc: dict, doc_id: str) -> list[tuple]:
    """Rows (cve, product_id, product, build, fixed_ubr, kb, severity, exploited, cvss, title, doc) for every
    Windows product a CVE's fix names with a FixedBuild (a.b.c.d)."""
    names = {p['ProductID']: p.get('Value') or '' for p in (doc.get('ProductTree') or {}).get('FullProductName') or []}
    rows = []
    for v in doc.get('Vulnerability') or []:
        cve = v.get('CVE')
        if not cve:
            continue
        title = (v.get('Title') or {}).get('Value')
        severity, exploited, cvss = _threats(v)
        for r in v.get('Remediations') or []:
            fb = r.get('FixedBuild') or ''
            m = re.fullmatch(r'(\d+\.\d+\.\d+)\.(\d+)', fb.strip())
            if r.get('Type') != 2 or not m:
                continue
            kb = _kb(r)
            for pid in r.get('ProductID') or []:
                product = names.get(pid, '')
                if not product.startswith('Windows'):
                    continue                                   # .NET Framework: parse_msrc_dotnet; Office, SQL: later
                rows.append((cve, pid, product, m.group(1), int(m.group(2)), kb, severity.get(pid),
                             int(pid in exploited), cvss.get(pid), title, doc_id))
    return rows


_DOTNET = re.compile(r'^Microsoft \.NET Framework (?P<what>.+?) on (?P<os>Windows .+)$')


def dotnet_family(what: str) -> tuple[str | None, bool]:
    """'3.5 AND 4.8' -> ('4.8', True); '4.6.2/4.7/4.7.1/4.7.2' -> ('4.6.2-4.7.2', False); '3.5' -> (None, True).
    The family is the 4.x line one update serves: 4.8.1, 4.8, or 4.6.2 to 4.7.2 (one update for all four)."""
    parts = [p.strip() for p in re.split(r'\s+AND\s+', what)]
    family, with_35 = None, False
    for p in parts:
        if re.match(r'^(3\.5|3\.0|2\.0)\b', p):
            with_35 = True
        elif p == '4.8.1':
            family = '4.8.1'
        elif p == '4.8':
            family = '4.8'
        elif re.match(r'^4\.(6\.2|7)', p):
            family = '4.6.2-4.7.2'
    return family, with_35


def dotnet_fixed(fb: str) -> dict:
    """A .NET FixedBuild, 'AND' or '&' between the runtimes: {'v4': '4.8.4813.0', 'v2': '2.0.50727.9077'}, or
    {'os': '10.0.14393.8519'} when the fix comes with Windows' own update (4.7.2 on Windows 10 1607).
    4.8.1 is sometimes written with five numbers (4.8.1.09320.02): the file version is 4.8.9320."""
    out = {}
    for part in re.split(r'\s*(?:\bAND\b|&)\s*', fb or ''):
        nums = [int(n) for n in re.findall(r'\d+', part)]
        if not nums:
            continue
        if nums[:2] == [4, 8] and len(nums) == 5 and nums[2] == 1:
            nums = [4, 8] + nums[3:]
        ver = '.'.join(str(n) for n in nums)
        if nums[0] == 10 and len(nums) == 4:
            out['os'] = ver
        elif nums[0] == 4 and len(nums) >= 3:
            out['v4'] = ver
        elif nums[:3] == [2, 0, 50727] and len(nums) == 4:
            out['v2'] = ver
    return out


def parse_msrc_dotnet(doc: dict, doc_id: str) -> list[tuple]:
    """Rows (cve, product_id, product, os_name, family, with_35, fixed_v4, fixed_v2, kb, severity, exploited, cvss,
    title, doc) for every .NET Framework product a CVE's fix names with a file version. A fix that comes with
    Windows' own update has its Windows build in fixed_v4 (10.0.b.u)."""
    names = {p['ProductID']: p.get('Value') or '' for p in (doc.get('ProductTree') or {}).get('FullProductName') or []}
    net = {pid: _DOTNET.match(n) for pid, n in names.items() if n.startswith('Microsoft .NET Framework')}
    rows = []
    for v in doc.get('Vulnerability') or []:
        cve = v.get('CVE')
        if not cve:
            continue
        title = (v.get('Title') or {}).get('Value')
        severity, exploited, cvss = _threats(v)
        for r in v.get('Remediations') or []:
            if r.get('Type') != 2:
                continue
            fixed = dotnet_fixed(r.get('FixedBuild') or '')
            if not fixed:
                continue
            kb = _kb(r)
            for pid in r.get('ProductID') or []:
                m = net.get(pid)
                if not m:
                    continue
                family, with_35 = dotnet_family(m.group('what'))
                v4 = fixed.get('os') or fixed.get('v4')
                if family is None:
                    v4 = None                                   # a 3.5-only product: only the 2.0 runtime counts
                v2 = fixed.get('v2') if with_35 else None
                if not v4 and not v2:
                    continue
                rows.append((cve, pid, names[pid], m.group('os').strip(), family, int(with_35), v4, v2, kb,
                             severity.get(pid), int(pid in exploited), cvss.get(pid), title, doc_id))
    return rows


def refresh_msrc(store, get=fetch, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    index = json.loads(get(MSRC_INDEX, 'application/json'))
    since = (now.year - MSRC_YEARS, now.month)
    with store.connect() as c:
        have = {r['id']: r['current'] for r in c.execute('SELECT id, current FROM msrc_docs')}
        # stores from before .NET Framework was read: those documents are read once more
        dotnet_missing = {r['id'] for r in c.execute('SELECT id FROM msrc_docs WHERE dotnet = 0')}
    todo = [u for u in index.get('value') or []
            if (_doc_month(u.get('ID')) or (0, 0)) >= since
            and (have.get(u['ID']) != u.get('CurrentReleaseDate') or u['ID'] in dotnet_missing)]
    done = 0
    for u in sorted(todo, key=lambda u: _doc_month(u['ID'])):
        doc = json.loads(get(MSRC_DOC.format(id=u['ID']), 'application/json'))
        rows = parse_msrc(doc, u['ID'])
        net = parse_msrc_dotnet(doc, u['ID'])
        del doc
        with store.write(), store.connect() as c:
            c.execute('DELETE FROM msrc WHERE doc = ?', (u['ID'],))
            c.execute('DELETE FROM msrc_dotnet WHERE doc = ?', (u['ID'],))
            c.executemany('INSERT OR REPLACE INTO msrc VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', rows)
            c.executemany('INSERT OR REPLACE INTO msrc_dotnet VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', net)
            c.execute('INSERT OR REPLACE INTO msrc_docs (id, current, dotnet) VALUES (?, ?, 1)',
                      (u['ID'], u.get('CurrentReleaseDate')))
        done += 1
    with store.write(), store.connect() as c:
        c.execute('UPDATE msrc_docs SET dotnet = 1 WHERE dotnet = 0')   # every document in the window was read again
    with store.connect() as c:
        latest = c.execute('SELECT id FROM msrc_docs').fetchall()
        n = c.execute('SELECT COUNT(*) FROM msrc').fetchone()[0]
        n_net = c.execute('SELECT COUNT(*) FROM msrc_dotnet').fetchone()[0]
    newest = max((r['id'] for r in latest), key=lambda i: _doc_month(i) or (0, 0), default=None)
    store.source_ok('msrc', newest, f'{n} Windows fixes, {n_net} .NET Framework fixes, {len(latest)} monthly documents '
                                    f'({done} read now)')
    return f'{done} documents'


# ------------------------------------------------------------------------------------------- KEV, EPSS, EOL
def refresh_kev(store, get=fetch) -> str:
    d = json.loads(get(KEV_URL, 'application/json'))
    rows = [(v['cveID'], v.get('dateAdded'), v.get('dueDate'), v.get('knownRansomwareCampaignUse'), v.get('vulnerabilityName'),
             v.get('vendorProject'), v.get('product'))
            for v in d.get('vulnerabilities') or [] if v.get('cveID')]
    if not rows:
        raise ValueError('the KEV catalogue is empty')
    with store.write(), store.connect() as c:
        c.execute('DELETE FROM kev')
        c.executemany('INSERT OR REPLACE INTO kev (cve, added, due, ransomware, name, vendor, product) '
                      'VALUES (?, ?, ?, ?, ?, ?, ?)', rows)
    store.source_ok('kev', d.get('dateReleased'), f'{len(rows)} CVEs')
    return f'{len(rows)} CVEs'


def refresh_epss(store, get=fetch) -> str:
    text = gzip.decompress(get(EPSS_URL)).decode('utf-8', 'replace')
    built = None
    lines = text.splitlines()
    if lines and lines[0].startswith('#'):
        m = re.search(r'score_date:([0-9T:\-+Z]+)', lines[0])
        built = m.group(1) if m else None
        lines = lines[1:]
    rows = []
    for r in csv.DictReader(lines):
        try:
            rows.append((r['cve'], float(r['epss']), float(r['percentile'])))
        except (KeyError, ValueError):
            continue
    if not rows:
        raise ValueError('the EPSS file has no scores')
    with store.write(), store.connect() as c:
        c.execute('DELETE FROM epss')
        c.executemany('INSERT OR REPLACE INTO epss VALUES (?, ?, ?)', rows)
    store.source_ok('epss', built, f'{len(rows)} CVEs')
    return f'{len(rows)} CVEs'


def refresh_eol(store, get=fetch) -> str:
    rows, failed = [], []
    for product in EOL_PRODUCTS:
        try:
            cycles = json.loads(get(EOL_URL.format(product=product), 'application/json'))
        except Exception as e:                                   # noqa: BLE001 — one product missing is fine
            failed.append(f'{product}: {e}')
            continue
        for c_ in cycles:
            rows.append((product, str(c_.get('cycle')), str(c_.get('eol')), str(c_.get('support')),
                         str(c_.get('extendedSupport')), int(bool(c_.get('lts'))), str(c_.get('latest') or ''),
                         c_.get('releaseLabel')))
    if not rows:
        raise ValueError('; '.join(failed) or 'no release cycles')
    with store.write(), store.connect() as c:
        c.execute('DELETE FROM eol')
        c.executemany('INSERT OR REPLACE INTO eol VALUES (?, ?, ?, ?, ?, ?, ?, ?)', rows)
    store.source_ok('eol', datetime.now(timezone.utc).date().isoformat(), f'{len(rows)} release cycles'
                    + (f'; not read: {", ".join(f.split(":")[0] for f in failed)}' if failed else ''))
    return f'{len(rows)} cycles'


# ------------------------------------------------------------------------------------------- winget, grype
def refresh_winget(store, data_dir: str, get=fetch) -> str:
    blob = get(WINGET_URL)
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        member = next((n for n in z.namelist() if n.replace('\\', '/').endswith('Public/index.db')), None)
        if not member:
            raise ValueError('the winget source has no Public/index.db')
        os.makedirs(os.path.join(data_dir, 'winget'), exist_ok=True)
        tmp = os.path.join(data_dir, 'winget', 'index.db.new')
        with z.open(member) as src, open(tmp, 'wb') as dst:
            shutil.copyfileobj(src, dst)
    os.replace(tmp, os.path.join(data_dir, 'winget', 'index.db'))
    store.source_ok('winget', datetime.now(timezone.utc).date().isoformat(), f'{len(blob) >> 20} MiB index')
    return 'index updated'


def grype_env(data_dir: str) -> dict:
    """Grype runs with a minimal environment: its cache, no proxy secrets, no update checks."""
    return {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': data_dir, 'GRYPE_DB_CACHE_DIR': os.path.join(data_dir, 'grype'),
            'GRYPE_CHECK_FOR_APP_UPDATE': 'false', 'GRYPE_DB_AUTO_UPDATE': 'false', 'GRYPE_DB_VALIDATE_AGE': 'false',
            'SSL_CERT_FILE': os.environ.get('SSL_CERT_FILE', '/etc/ssl/certs/ca-certificates.crt'),
            **{k: v for k, v in os.environ.items() if k.lower() in ('https_proxy', 'http_proxy', 'no_proxy')}}


def grype_status(data_dir: str, run=subprocess.run) -> dict:
    r = run(['grype', 'db', 'status', '-o', 'json'], capture_output=True, text=True, timeout=120, env=grype_env(data_dir))
    try:
        return json.loads(r.stdout) if r.returncode == 0 else {}
    except ValueError:
        return {}


def refresh_grype(store, data_dir: str, run=subprocess.run) -> str:
    r = run(['grype', 'db', 'update'], capture_output=True, text=True, timeout=3600, env=grype_env(data_dir))
    if r.returncode != 0:
        raise RuntimeError(' '.join((r.stderr or r.stdout or 'grype db update failed').split())[-300:])
    st = grype_status(data_dir, run)
    if not st.get('valid'):
        raise RuntimeError('the Grype database is not valid after the update')
    store.source_ok('grype', st.get('built'), f"schema {st.get('schemaVersion')}")
    return f"built {st.get('built')}"


# ------------------------------------------------------------------------------------------- schedule
REFRESH_EVERY = {'grype': timedelta(hours=24), 'msrc': timedelta(hours=24), 'kev': timedelta(hours=12),
                 'epss': timedelta(hours=24), 'eol': timedelta(days=7), 'winget': timedelta(hours=24)}
RETRY_AFTER = timedelta(hours=1)


def due(store, now: float | None = None) -> list[str]:
    now = now or time.time()
    st = store.sources()
    out = []
    for name, every in REFRESH_EVERY.items():
        s = st.get(name) or {}
        last_ok, tried = s.get('refreshed') or 0, s.get('tried') or 0
        if now - last_ok >= every.total_seconds() and now - tried >= RETRY_AFTER.total_seconds():
            out.append(name)
    return out


def refresh(store, data_dir: str, names: list[str]) -> dict:
    jobs = {'grype': lambda: refresh_grype(store, data_dir), 'msrc': lambda: refresh_msrc(store),
            'kev': lambda: refresh_kev(store), 'epss': lambda: refresh_epss(store), 'eol': lambda: refresh_eol(store),
            'winget': lambda: refresh_winget(store, data_dir)}
    out = {}
    for n in names:
        try:
            out[n] = jobs[n]()
            log.info('source %s refreshed: %s', n, out[n])
        except Exception as e:                                   # noqa: BLE001 — the previous data stays
            store.source_failed(n, f'{type(e).__name__}: {e}')
            log.warning('source %s not refreshed: %s', n, e)
            out[n] = f'error: {e}'
    return out
