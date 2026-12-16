"""
unchecked.py — known-exploited CVEs this scan cannot check (plans/PLAN-vuln-scan.md, "not checked").

The scan checks Windows itself and .NET Framework (MSRC rows), the packages of the Linux distributions Grype
knows, and, for other Windows programs, only whether they are outdated. A CVE on CISA's known-exploited list that
none of those covers would otherwise be invisible: Exchange, SharePoint, appliances. A .NET Framework CVE is
listed only for a system whose .NET Framework could not be checked (a proxy before 0.7.1, a version out of
support): NemesIIS, December 2026, is why this list exists.

  recent(store, data_dir)    the KEV entries of the last DAYS days that no source checks
  on_system(entries, sys)    those that concern something installed on one system of a VM, with the reason

How long an entry stays: a Windows program winget knows shows for PROGRAM_DAYS while winget calls the installed
copy outdated (and goes as soon as it is current); everything else (.NET Framework, Exchange, Linux packages,
programs winget does not know) for DAYS, since nothing tells when it was patched.

"Installed" is a heuristic on names: the KEV entry's product against program names (Windows) or package names
(Linux), plus a few Microsoft products the inventory reads directly. It errs towards showing an entry: a
false "possibly affected" costs a look, a miss costs what NemesIIS would have cost.
"""
from __future__ import annotations

import glob
import os
import re
import sqlite3
import threading
from datetime import date, timedelta

DAYS = 90
PROGRAM_DAYS = 365
# Grype providers of the distributions the scan matches packages of (nvd, github and the like do not count:
# they carry CVEs for any product, not a distribution's verdict on its packages)
LINUX_PROVIDERS = ('debian', 'ubuntu', 'rhel', 'alma', 'rocky', 'sles', 'alpine', 'oracle', 'amazon', 'fedora',
                   'mariner', 'photon')
# not a VM: phones, tablets, Macs
NOT_A_VM = re.compile(r'\b(iOS|iPadOS|macOS|watchOS|tvOS|visionOS|Android|Pixel|WhatsApp|Mobile Devices?)\b', re.I)
STOP = {'server', 'servers', 'multiple', 'products', 'product', 'software', 'series', 'edition', 'core', 'the', 'and',
        'for', 'web', 'enterprise', 'platform', 'management', 'manager', 'suite', 'application', 'applications',
        'microsoft', 'service', 'services', 'system', 'systems', 'online', 'cloud', 'data', 'center', 'version'}
# Microsoft products by what the inventory shows of them (the KEV product name, as CISA writes it)
MS_PROGRAMS = [
    (re.compile(r'^Exchange', re.I), re.compile(r'Microsoft Exchange Server', re.I)),
    (re.compile(r'^(Office|Outlook|Word|Excel|PowerPoint|Access|Publisher|365)', re.I),
     re.compile(r'Microsoft (Office|365|Outlook)|Microsoft (Word|Excel|PowerPoint|Access|Publisher) ', re.I)),
    (re.compile(r'^SharePoint', re.I), re.compile(r'SharePoint', re.I)),
    (re.compile(r'^SQL Server', re.I), re.compile(r'Microsoft SQL Server \d', re.I)),
    (re.compile(r'^Skype for Business|^Lync', re.I), re.compile(r'Skype for Business Server|Lync Server', re.I)),
    (re.compile(r'^Dynamics', re.I), re.compile(r'Dynamics', re.I)),
    (re.compile(r'^Visual Studio', re.I), re.compile(r'Visual Studio (Community|Professional|Enterprise|Build)', re.I)),
]

_cache: dict = {'key': None, 'entries': []}
_cache_lock = threading.Lock()


def _grype_db(data_dir: str) -> str | None:
    found = sorted(glob.glob(os.path.join(data_dir, 'grype', '*', 'vulnerability.db')))
    return found[-1] if found else None


def checked(store, data_dir: str, cves: list[str]) -> dict:
    """{cve: {'windows': bool, 'dotnet': bool, 'linux': bool}}: whether the MSRC rows (Windows, .NET Framework)
    or a distribution's data cover it."""
    out = {c: {'windows': False, 'dotnet': False, 'linux': False} for c in cves}
    with store.connect() as c:
        for cve in cves:
            out[cve]['windows'] = c.execute('SELECT 1 FROM msrc WHERE cve = ? LIMIT 1', (cve,)).fetchone() is not None
            out[cve]['dotnet'] = c.execute('SELECT 1 FROM msrc_dotnet WHERE cve = ? LIMIT 1', (cve,)).fetchone() is not None
    path = _grype_db(data_dir)
    if path:
        try:
            g = sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=10)
            try:
                for cve in cves:
                    provs = {r[0] for r in g.execute('SELECT DISTINCT provider_id FROM vulnerability_handles '
                                                     'WHERE name = ? COLLATE NOCASE', (cve,))}
                    out[cve]['linux'] = bool(provs & set(LINUX_PROVIDERS))
            finally:
                g.close()
        except sqlite3.Error:
            pass                       # Grype swaps its database while refreshing: Linux coverage unknown this time
    return out


def recent(store, data_dir: str, days: int = DAYS, today: date | None = None) -> list[dict]:
    """KEV entries added in the last `days` days that no source checks, newest first. Cached per data version.
    Those the .NET Framework rows cover are in it too, marked dotnet_checked: they count only where the
    scan could not check .NET Framework."""
    today = today or date.today()
    srcs = store.sources()
    key = (today.isoformat(), days, tuple(sorted((n, s.get('refreshed')) for n, s in srcs.items())))
    with _cache_lock:
        if _cache['key'] == key:
            return _cache['entries']
    since = (today - timedelta(days=days)).isoformat()
    with store.connect() as c:
        rows = [dict(r) for r in c.execute('SELECT * FROM kev WHERE added >= ? ORDER BY added DESC, cve', (since,))]
        epss = {r['cve']: r['score'] for r in c.execute(
            f"SELECT cve, score FROM epss WHERE cve IN ({','.join('?' * len(rows))})", [r['cve'] for r in rows])} if rows else {}
    cov = checked(store, data_dir, [r['cve'] for r in rows])
    out = []
    for r in rows:
        if cov[r['cve']]['windows'] or cov[r['cve']]['linux']:
            continue
        if NOT_A_VM.search(f"{r.get('vendor') or ''} {r.get('product') or ''} {r.get('name') or ''}"):
            continue
        out.append({'cve': r['cve'], 'added': r['added'], 'due': r.get('due'), 'ransomware': r.get('ransomware') == 'Known',
                    'title': r.get('name'), 'vendor': r.get('vendor'), 'product': r.get('product'),
                    'epss': epss.get(r['cve']), 'dotnet_checked': cov[r['cve']]['dotnet']})
    with _cache_lock:
        _cache.update(key=key, entries=out)
    return out


def _tokens(s: str, shortest: int = 3) -> set[str]:
    return {t for t in re.findall(r'[a-z0-9]+', (s or '').lower())
            if len(t) >= shortest and t not in STOP and not t.isdigit()}


def _program_match(entry: dict, name: str, publisher: str = '') -> bool:
    """Every telling word of vendor and product is in the program's name or publisher: 'Plex Media Server'
    matches Plex Media Server (publisher Plex), never Windows Media Player; 'Acronis Backup' matches
    'Acronis Cyber Backup 15'."""
    want = _tokens(f"{entry.get('vendor') or ''} {entry.get('product') or ''}", shortest=2)
    if not want:
        return False
    return want <= (_tokens(name, 2) | _tokens(publisher, 2))


def _package_match(entry: dict, pkg: str) -> bool:
    """A Linux package carries the product as one word, or that word plus a suffix: plexmediaserver, geoserver,
    drupal, drupal-core. Never a bare prefix: 'Drupal Core' must not match coreutils."""
    pkg = (pkg or '').lower()
    if not pkg:
        return False
    product, vendor = entry.get('product') or '', entry.get('vendor') or ''
    cands = {re.sub(r'[^a-z0-9]', '', product.lower()), re.sub(r'[^a-z0-9]', '', (vendor + product).lower())}
    # one word on its own only when it is the whole product (GeoServer), or the vendor when the product says
    # nothing (Drupal 'Core'): 'Media Server' must not shrink to media (media-types), 'Nx Console' to console
    if re.fullmatch(r'[A-Za-z0-9]+', product.strip()) and _tokens(product):
        cands.add(product.strip().lower())
    elif not _tokens(product) and len(_tokens(vendor)) == 1:
        cands.add(next(iter(_tokens(vendor))))
    cands = {c for c in cands if len(c) >= 4 and c not in STOP}
    return any(pkg == c or pkg.startswith(c + '-') for c in cands)


def on_system(entries: list[dict], system: dict, app_status: list[dict] | None = None,
              today: date | None = None, dotnet_checked: bool = False) -> list[dict]:
    """The entries that concern something installed on this system, each with why ({'via': ..., ...}).
    `entries` may reach back PROGRAM_DAYS; `app_status` is matching.app_status's verdict per program;
    `dotnet_checked`: the scan checked this system's .NET Framework against the MSRC rows."""
    today = today or date.today()
    short = (today - timedelta(days=DAYS)).isoformat()
    status = {(a.get('name'), a.get('version')): a.get('status') for a in app_status or []}
    out = []
    kind = system.get('kind')
    apps = system.get('apps') or []
    products = system.get('products') or {}
    # Windows services are {name, start, type}; Linux lists unit names
    services = {(s.get('name') or '').lower(): s for s in system.get('services') or [] if isinstance(s, dict)}
    for e in entries:
        if e.get('dotnet_checked') and (dotnet_checked or kind != 'windows'):
            continue                                    # a finding of the scan itself, if it applies
        vendor, product = (e.get('vendor') or ''), (e.get('product') or '')
        why = None
        if kind == 'windows':
            if vendor.lower() == 'microsoft':
                if re.search(r'\.NET Framework|ASP\.NET', product, re.I) and products.get('dotnet_framework'):
                    iis = services.get('w3svc')
                    why = {'via': 'dotnet', 'version': products['dotnet_framework'].get('version'),
                           'iis': bool(iis) and iis.get('start') != 4}
                else:
                    for want, prog in MS_PROGRAMS:
                        if want.search(product):
                            hit = next((a for a in apps if prog.search(a.get('name') or '')), None)
                            if hit:
                                why = {'via': 'program', 'program': hit.get('name'), 'version': hit.get('version')}
                            elif want.pattern.startswith('^SQL') and products.get('sql'):
                                why = {'via': 'program', 'program': 'SQL Server', 'version': None}
                            break
            else:
                hit = next((a for a in apps if _program_match(e, a.get('name') or '', a.get('publisher') or '')), None)
                if hit:
                    why = {'via': 'program', 'program': hit.get('name'), 'version': hit.get('version')}
        elif kind == 'linux' and vendor.lower() != 'microsoft':
            hit = next((p for p in system.get('packages') or [] if _package_match(e, p.get('name'))), None)
            if hit:
                why = {'via': 'package', 'program': hit.get('name'), 'version': hit.get('version')}
        if not why:
            continue
        verdict = status.get((why.get('program'), why.get('version'))) if why['via'] == 'program' and kind == 'windows' else None
        if verdict == 'current':
            continue                                    # winget: the newest version is installed
        if verdict != 'outdated' and str(e.get('added') or '') < short:
            continue                                    # no version signal: only the recent ones
        out.append({**e, 'why': dict(why, status=verdict) if verdict else why})
    return out
