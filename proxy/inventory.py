"""
inventory.py — what is installed on a mounted guest, read offline (vulnerability scan).

The backup service mounts a fresh snapshot's clones (or a restore point) read-only and asks for the
inventory; matching it against vulnerability data happens on HCM, not here. Only facts are returned:
the OS, its packages or installed programs, kernels, pending reboot, and the state that mitigation
checks need (services, firewall rules).

Everything on the guest is untrusted: paths are resolved inside the guest's own filesystem (links
included), files are size-capped, and parse errors end up as notes, never as a failed scan.

- Linux: os-release, dpkg status, rpm database (sqlite, EL9+ / Fedora), apk installed. Berkeley DB / ndb rpm
  databases (EL8 and older, SUSE) are reported as not supported yet.
- Windows: SOFTWARE and SYSTEM hives (transaction logs replayed into a scratch copy), every profile's
  NTUSER.DAT for per-user installs, and the file versions of the .NET Framework runtimes (the registry does not
  change with .NET security updates; the files do).
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import json
import resource
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile

import checks as checks_mod
import regf
from mounts import _resolve_in_root

log = logging.getLogger('proxy.inventory')
MAX_TEXT = 64 << 20          # dpkg status, apk installed: far below this in practice
MAX_HIVE = 1 << 30           # SOFTWARE hives reach a few hundred MiB on old servers
MAX_RULE_FILE = 256 << 10    # firewall configuration files returned as text
MAX_PROFILES = 500
MAX_RSRC = 32 << 20          # a PE file's resource section, where its version is
MAX_DOTNET_FILES = 3000      # DLLs looked at per .NET runtime directory (a few hundred in practice)
# Windows hives are parsed in a child process: a guest's registry is untrusted input, and a hive that
# makes the parser eat memory or loop must cost that scan, never the proxy (a 2 GiB proxy VM died on one).
WINDOWS_MEMORY = 640 << 20                     # private memory of the parsing child; under the container's 1 GiB
WINDOWS_SECONDS = 900


# ------------------------------------------------------------------------------------------ paths
def find_ci(root: str, rel: str) -> str | None:
    """root/rel matched case-insensitively per component (NTFS mounted by ntfs-3g is case-sensitive,
    Windows is not), links resolved inside the guest. None when it does not exist."""
    cur = []
    for part in [p for p in rel.split('/') if p]:
        base = _resolve_in_root(root, cur)
        try:
            names = os.listdir(base)
        except OSError:
            return None
        hit = part if part in names else next((n for n in names if n.lower() == part.lower()), None)
        if hit is None:
            return None
        cur.append(hit)
    path = _resolve_in_root(root, cur)
    return path if os.path.exists(path) else None


def read_text(path: str | None, cap: int = MAX_TEXT) -> str | None:
    if not path or not os.path.isfile(path):
        return None
    if os.path.getsize(path) > cap:
        raise ValueError(f'{os.path.basename(path)} is larger than {cap >> 20} MiB')
    with open(path, 'rb') as fh:
        return fh.read().decode('utf-8', 'replace')


# ------------------------------------------------------------------------------------------ Linux
def parse_os_release(text: str) -> dict:
    out = {}
    for line in (text or '').splitlines():
        m = re.match(r'^([A-Z_][A-Z0-9_]*)=(.*)$', line.strip())
        if m:
            v = m.group(2).strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in '"\'':
                v = v[1:-1]
            out[m.group(1)] = v
    return {k: out.get(k) for k in ('ID', 'ID_LIKE', 'VERSION_ID', 'VERSION_CODENAME', 'PRETTY_NAME', 'NAME')}


def parse_dpkg_status(text: str) -> list[dict]:
    """Installed packages only ('install ok installed'); Source carries the source package and, when it
    differs, its version: what distro security trackers are keyed on."""
    out = []
    for block in re.split(r'\n\s*\n', text or ''):
        f = {}
        key = None
        for line in block.splitlines():
            if line[:1] in (' ', '\t') and key:
                continue                                 # continuation (Description, Conffiles)
            k, sep, v = line.partition(':')
            if sep:
                key = k.strip()
                f[key] = v.strip()
        if not f.get('Package') or 'installed' not in (f.get('Status') or '').split()[-1:]:
            continue
        src, src_ver = f.get('Source') or f['Package'], f.get('Version')
        m = re.match(r'^(\S+)\s*\((.+)\)$', src)
        if m:
            src, src_ver = m.group(1), m.group(2)
        out.append({'name': f['Package'], 'version': f.get('Version'), 'arch': f.get('Architecture'),
                    'source': src, 'source_version': src_ver})
    return out


def parse_apk_installed(text: str) -> list[dict]:
    out = []
    for block in re.split(r'\n\s*\n', text or ''):
        f = {}
        for line in block.splitlines():
            if len(line) > 2 and line[1] == ':':
                f.setdefault(line[0], line[2:])
        if f.get('P'):
            out.append({'name': f['P'], 'version': f.get('V'), 'arch': f.get('A'), 'source': f.get('o') or f['P'],
                        'source_version': f.get('V')})
    return out


# rpm header tags (rpmtag.h)
_RPM_TAGS = {1000: 'name', 1001: 'version', 1002: 'release', 1003: 'epoch', 1022: 'arch', 1044: 'sourcerpm'}


def parse_rpm_header(blob: bytes) -> dict:
    """One package header as stored in rpmdb.sqlite: index count, data length, 16-byte index entries
    (tag, type, offset, count; big-endian), then the data store."""
    il, dl = struct.unpack_from('>II', blob, 0)
    if il > 100000 or 8 + il * 16 + dl > len(blob):
        raise ValueError('not an rpm header')
    store = 8 + il * 16
    out = {}
    for i in range(il):
        tag, typ, off, cnt = struct.unpack_from('>IIiI', blob, 8 + i * 16)
        name = _RPM_TAGS.get(tag)
        if not name or off < 0 or off >= dl:
            continue
        if typ == 6 or typ == 9:                                     # STRING, I18NSTRING
            end = blob.index(b'\0', store + off)
            out[name] = blob[store + off:end].decode('utf-8', 'replace')
        elif typ == 4 and cnt >= 1:                                  # INT32 (epoch)
            out[name] = struct.unpack_from('>I', blob, store + off)[0]
    return out


def parse_rpmdb_sqlite(path: str) -> list[dict]:
    # immutable=1: the guest filesystem is mounted read-only; sqlite must not try to create a journal or -shm file
    con = sqlite3.connect(f'file:{path}?mode=ro&immutable=1', uri=True)
    try:
        out = []
        for (blob,) in con.execute('SELECT blob FROM Packages'):
            h = parse_rpm_header(bytes(blob))
            if not h.get('name') or h['name'] == 'gpg-pubkey':
                continue
            src = h.get('sourcerpm') or ''
            m = re.match(r'^(.+)-([^-]+)-([^-]+)\.src\.rpm$', src)
            evr = f"{h.get('epoch', 0)}:{h.get('version')}-{h.get('release')}"
            out.append({'name': h['name'], 'version': evr, 'arch': h.get('arch'),
                        'source': m.group(1) if m else h['name'], 'source_version': evr})
        return out
    finally:
        con.close()


def linux_systemd(root: str) -> dict:
    """Enabled units (symlinks in *.wants / *.requires) and masked units (linked to /dev/null) under
    /etc/systemd/system: what a "service disabled" mitigation check needs."""
    base = find_ci(root, 'etc/systemd/system')
    enabled, masked = set(), set()
    if base and os.path.isdir(base):
        for dirpath, dirnames, files in os.walk(base):
            for f in files + dirnames:
                full = os.path.join(dirpath, f)
                if not os.path.islink(full):
                    continue
                target = os.readlink(full)
                if target == '/dev/null':
                    masked.add(f)
                elif dirpath.endswith(('.wants', '.requires')):
                    enabled.add(f)
    return {'enabled': sorted(enabled), 'masked': sorted(masked)}


_FIREWALL_FILES = ('etc/nftables.conf', 'etc/iptables/rules.v4', 'etc/iptables/rules.v6', 'etc/sysconfig/iptables',
                   'etc/sysconfig/ip6tables', 'etc/ufw/user.rules', 'etc/ufw/user6.rules')


def linux_firewall(root: str) -> list[dict]:
    out = []
    paths = [(p, find_ci(root, p)) for p in _FIREWALL_FILES]
    zones = find_ci(root, 'etc/firewalld/zones')
    if zones and os.path.isdir(zones):
        paths += [(f'etc/firewalld/zones/{z}', os.path.join(zones, z)) for z in sorted(os.listdir(zones)) if z.endswith('.xml')]
    for rel, p in paths:
        if p and os.path.isfile(p) and not os.path.islink(p):
            size = os.path.getsize(p)
            with open(p, 'rb') as fh:
                data = fh.read(MAX_RULE_FILE)
            out.append({'path': '/' + rel, 'size': size, 'sha256': hashlib.sha256(data).hexdigest() if size <= MAX_RULE_FILE else None,
                        'text': data.decode('utf-8', 'replace') if size <= MAX_RULE_FILE else None})
    return out


def linux_system(root: str, notes: list[str]) -> dict | None:
    osr = find_ci(root, 'etc/os-release') or find_ci(root, 'usr/lib/os-release')
    if not osr:
        return None
    sysinfo = {'kind': 'linux', 'os': parse_os_release(read_text(osr) or ''), 'packages': [], 'package_manager': None}
    dpkg, apk = find_ci(root, 'var/lib/dpkg/status'), find_ci(root, 'lib/apk/db/installed')
    rpm_sqlite = find_ci(root, 'var/lib/rpm/rpmdb.sqlite') or find_ci(root, 'usr/lib/sysimage/rpm/rpmdb.sqlite')
    rpm_old = find_ci(root, 'var/lib/rpm/Packages') or find_ci(root, 'var/lib/rpm/Packages.db') or find_ci(root, 'usr/lib/sysimage/rpm/Packages.db')
    try:
        if dpkg:
            sysinfo.update(package_manager='dpkg', packages=parse_dpkg_status(read_text(dpkg)))
        elif rpm_sqlite:
            sysinfo.update(package_manager='rpm', packages=parse_rpmdb_sqlite(rpm_sqlite))
        elif apk:
            sysinfo.update(package_manager='apk', packages=parse_apk_installed(read_text(apk)))
        elif rpm_old:
            sysinfo['package_manager'] = 'rpm'
            notes.append('rpm database in Berkeley DB / ndb format (EL8 and older, SUSE): not supported yet')
        else:
            notes.append('no package database found (dpkg, rpm or apk)')
    except (ValueError, OSError, sqlite3.Error, struct.error) as e:
        notes.append(f'package database could not be read: {e}')
    names = [p['name'] for p in sysinfo['packages']]
    sysinfo['kernels'] = sorted({p['version'] if p['name'] in ('kernel', 'kernel-core') else p['name'][len('linux-image-'):]
                                 for p in sysinfo['packages'] if re.match(r'^linux-image-\d', p['name']) or p['name'] in ('kernel', 'kernel-core')})
    sysinfo['services'] = linux_systemd(root)
    sysinfo['firewall'] = linux_firewall(root)
    sysinfo['package_count'] = len(names)
    return sysinfo


# ------------------------------------------------------------------------------------------ Windows
def Hive(path: str, scratch: str, notes: list[str], label: str, replay: bool = True) -> regf.Hive:
    """A hive ready to read. A hive Windows had not yet reconciled with its transaction logs is copied to
    scratch and the logs replayed there first (regf.replay): worth it for SOFTWARE / SYSTEM (OS build,
    services), not for a profile's NTUSER.DAT, where only the per-user Uninstall key is read. Tests pass a
    dict-backed stand-in with the same two calls (values, subkeys)."""
    src = path
    if replay:
        logs = [p for p in (find_ci(os.path.dirname(path), os.path.basename(path) + ext) for ext in ('.LOG1', '.LOG2'))
                if p and os.path.isfile(p)]
        try:
            src, _, note = regf.replay(path, logs, os.path.join(scratch, f'{label.replace(" ", "_")}.replayed'))
            if note:
                notes.append(f'{label}: {note}')
        except (OSError, regf.RegfError) as e:                        # a dirty hive is still readable
            notes.append(f'{label}: transaction logs not applied ({type(e).__name__}: {e}); read as last written')
    return regf.Hive.open(src)


def unpack_guid(packed: str) -> str | None:
    """Installer\\UpgradeCodes stores GUIDs 'packed' (each group reversed); back to {XXXXXXXX-...}."""
    s = packed.strip('{}').replace('-', '')
    if len(s) != 32 or not re.fullmatch(r'[0-9A-Fa-f]{32}', s):
        return None
    a, b, c = s[0:8][::-1], s[8:12][::-1], s[12:16][::-1]
    rest = ''.join(s[i:i + 2][::-1] for i in range(16, 32, 2))
    return '{%s-%s-%s-%s-%s}' % (a, b, c, rest[:4], rest[4:])


def uninstall_entries(hive, path: str, scope: str) -> list[dict]:
    out = []
    for name, v in hive.subkeys(path):
        if not v.get('DisplayName') or v.get('SystemComponent') == 1 or v.get('ParentKeyName'):
            continue                                                   # updates and components of a product
        out.append({'scope': scope, 'key': name, 'name': str(v['DisplayName']), 'version': v.get('DisplayVersion'),
                    'publisher': v.get('Publisher'), 'msi': bool(v.get('WindowsInstaller'))})
    return out


def windows_os(software, system) -> dict:
    cv = software.values(r'\Microsoft\Windows NT\CurrentVersion') or {}
    sel = system.values(r'\Select') or {}
    cs = f"\\ControlSet{int(sel.get('Current') or 1):03d}"
    rr = r'\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired'
    pending = {
        'windows_update': software.values(rr) is not None,
        'component_servicing': software.values(r'\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending') is not None,
        'file_rename': bool((system.values(cs + r'\Control\Session Manager') or {}).get('PendingFileRenameOperations')),
    }
    return {'os': {k: cv.get(k) for k in ('ProductName', 'EditionID', 'InstallationType', 'DisplayVersion', 'ReleaseId',
                                          'CurrentBuild', 'UBR')},
            'pending_reboot': pending, 'control_set': cs}


def windows_products(software) -> dict:
    """Microsoft products MSRC covers that do not show as a build number of Windows itself."""
    out = {}
    c2r = software.values(r'\Microsoft\Office\ClickToRun\Configuration')
    if c2r:
        out['office_c2r'] = {k: c2r.get(k) for k in ('VersionToReport', 'Platform', 'ProductReleaseIds', 'CDNBaseUrl')}
    ndp = software.values(r'\Microsoft\NET Framework Setup\NDP\v4\Full')
    v35 = software.values(r'\Microsoft\NET Framework Setup\NDP\v3.5') or {}
    if ndp:
        out['dotnet_framework'] = {'release': ndp.get('Release'), 'version': ndp.get('Version'),
                                   'v35': v35.get('Install') == 1}
    elif v35.get('Install') == 1:
        out['dotnet_framework'] = {'release': None, 'version': None, 'v35': True}
    sql = []
    for inst, iid in (software.values(r'\Microsoft\Microsoft SQL Server\Instance Names\SQL') or {}).items():
        setup = software.values(rf'\Microsoft\Microsoft SQL Server\{iid}\Setup') or {}
        sql.append({'instance': inst, 'id': iid, 'version': setup.get('Version'), 'patch_level': setup.get('PatchLevel'),
                    'edition': setup.get('Edition')})
    if sql:
        out['sql_server'] = sql
    return out


_VS_FIXEDFILEINFO = b'\xbd\x04\xef\xfe'


def pe_file_version(path: str) -> tuple[int, int, int, int] | None:
    """The FileVersion (a, b, c, d) in a PE file's VS_FIXEDFILEINFO, read from its .rsrc section only. Native
    DLLs and .NET assemblies both carry one. None for anything else."""
    with open(path, 'rb') as fh:
        head = fh.read(64)
        if len(head) < 64 or head[:2] != b'MZ':
            return None
        pe = struct.unpack_from('<I', head, 0x3c)[0]
        if pe > 1 << 20:
            return None
        fh.seek(pe)
        hdr = fh.read(24)
        if len(hdr) < 24 or hdr[:4] != b'PE\0\0':
            return None
        nsec, = struct.unpack_from('<H', hdr, 6)
        optsize, = struct.unpack_from('<H', hdr, 20)
        fh.seek(pe + 24 + optsize)
        table = fh.read(40 * min(nsec, 96))
        for i in range(len(table) // 40):
            if table[i * 40:i * 40 + 8].rstrip(b'\0') != b'.rsrc':
                continue
            size, ptr = struct.unpack_from('<II', table, i * 40 + 16)
            if size > MAX_RSRC:
                return None
            fh.seek(ptr)
            data = fh.read(size)
            at = data.find(_VS_FIXEDFILEINFO)
            while 0 <= at <= len(data) - 16:
                if struct.unpack_from('<I', data, at + 4)[0] == 0x10000:      # dwStrucVersion 1.0
                    ms, ls = struct.unpack_from('<II', data, at + 8)
                    return ms >> 16, ms & 0xffff, ls >> 16, ls & 0xffff
                at = data.find(_VS_FIXEDFILEINFO, at + 1)
            return None
    return None


def dotnet_files(root: str) -> dict:
    """The newest file version among the DLLs of each .NET Framework runtime: v4 (4.x, Framework64 or Framework
    v4.0.30319) and v2 (the 2.0.50727 runtime 3.5 runs on). An update replaces some files; the newest version
    present tells which update is installed. Links inside the directory are not followed."""
    out = {}
    for key, major, dirs in (('v4', 4, ('Windows/Microsoft.NET/Framework64/v4.0.30319', 'Windows/Microsoft.NET/Framework/v4.0.30319')),
                             ('v2', 2, ('Windows/Microsoft.NET/Framework64/v2.0.50727', 'Windows/Microsoft.NET/Framework/v2.0.50727'))):
        for rel in dirs:
            d = find_ci(root, rel)
            if not d or not os.path.isdir(d):
                continue
            best, read = None, 0
            for name in sorted(os.listdir(d))[:MAX_DOTNET_FILES]:
                p = os.path.join(d, name)
                if not name.lower().endswith('.dll') or os.path.islink(p) or not os.path.isfile(p):
                    continue
                try:
                    v = pe_file_version(p)
                except (OSError, struct.error):
                    continue
                read += 1
                if v and v[0] == major and (best is None or v > best):
                    best = v
            if best:
                out[key] = '.'.join(str(n) for n in best)
                out[f'{key}_files'] = read
                break
    return out


def windows_services(system, cs: str) -> list[dict]:
    return [{'name': n, 'start': v.get('Start'), 'type': v.get('Type')}
            for n, v in system.subkeys(cs + r'\Services') if isinstance(v.get('Start'), int)]


def windows_firewall(software, system, cs: str) -> list[dict]:
    out = [{'id': k, 'source': 'local', 'rule': str(v)}
           for k, v in (system.values(cs + r'\Services\SharedAccess\Parameters\FirewallPolicy\FirewallRules') or {}).items()]
    out += [{'id': k, 'source': 'gpo', 'rule': str(v)}
            for k, v in (software.values(r'\Policies\Microsoft\WindowsFirewall\FirewallRules') or {}).items()]
    return out


def windows_system(root: str, scratch: str, notes: list[str], open_hive=Hive, checks: list[dict] | None = None) -> dict | None:
    cfg = find_ci(root, 'Windows/System32/config')
    sw_path = find_ci(root, 'Windows/System32/config/SOFTWARE')
    sy_path = find_ci(root, 'Windows/System32/config/SYSTEM')
    if not cfg or not sw_path or not sy_path:
        return None
    for p in (sw_path, sy_path):
        if os.path.getsize(p) > MAX_HIVE:
            notes.append(f'{os.path.basename(p)} hive larger than {MAX_HIVE >> 20} MiB: not read')
            return {'kind': 'windows', 'os': {}, 'apps': []}
    software = open_hive(sw_path, scratch, notes, 'SOFTWARE')
    system = open_hive(sy_path, scratch, notes, 'SYSTEM')
    info = windows_os(software, system)
    cs = info.pop('control_set')
    apps = uninstall_entries(software, r'\Microsoft\Windows\CurrentVersion\Uninstall', 'machine-64') + \
        uninstall_entries(software, r'\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall', 'machine-32')
    profiles = []
    users = find_ci(root, 'Users')
    for u in sorted(os.listdir(users))[:MAX_PROFILES] if users and os.path.isdir(users) else []:
        nt = find_ci(root, f'Users/{u}/NTUSER.DAT')
        if not nt or not os.path.isfile(nt) or os.path.getsize(nt) > MAX_HIVE:
            continue
        try:
            entries = uninstall_entries(open_hive(nt, scratch, notes, f'profile {u}', replay=False),
                                        r'\Software\Microsoft\Windows\CurrentVersion\Uninstall', 'user')
        except Exception as e:                                       # noqa: BLE001 — one broken profile must not end the scan
            notes.append(f'profile {u}: NTUSER.DAT not readable ({type(e).__name__})')
            continue
        profiles.append(u)
        for e in entries:
            e['profile'] = u
        apps += entries
    upgrade = {}
    for packed_upgrade, vals in software.subkeys(r'\Classes\Installer\UpgradeCodes'):
        for packed_product in vals:
            p, u = unpack_guid(packed_product), unpack_guid(packed_upgrade)
            if p and u:
                upgrade[p.upper()] = u.upper()
    for a in apps:
        if a['key'].startswith('{') and a['key'].upper() in upgrade:
            a['upgrade_code'] = upgrade[a['key'].upper()]
    products = windows_products(software)
    try:
        files = dotnet_files(root)
    except OSError as e:
        files = {}
        notes.append(f'.NET Framework files not read ({type(e).__name__})')
    if files:
        products['dotnet_files'] = files
    out = {'kind': 'windows', **info, 'apps': apps, 'profiles_read': len(profiles), 'products': products,
           'services': windows_services(system, cs), 'firewall': windows_firewall(software, system, cs)}
    if checks:
        # mitigation checks on the hives already open; answers only (checks.py), kept apart from the inventory
        out['_checks'] = {}
        for c in checks:
            if c['kind'] == 'registry_value':
                try:
                    out['_checks'][c['id']] = checks_mod.registry(c, {'software': software, 'system': system}, cs)
                except Exception as e:                               # noqa: BLE001 — a damaged key: cannot tell
                    out['_checks'][c['id']] = (None, f'not readable ({type(e).__name__})')
    for label, h in (('SOFTWARE', software), ('SYSTEM', system)):
        skipped = sorted(set(getattr(h, 'skipped', [])))
        if skipped:
            notes.append(f'{label}: {len(skipped)} damaged registry key(s) skipped (first: {skipped[0]})')
    return out


def _limits(memory: int):
    def apply():
        # heap and other private memory only: the mapped hive files are page cache, which the kernel can drop
        resource.setrlimit(resource.RLIMIT_DATA, (memory, memory))
        os.nice(10)                                              # a scan never starves a backup copy on the same proxy
    return apply


def windows_isolated(root: str, scratch: str, notes: list[str], memory: int = WINDOWS_MEMORY,
                     seconds: int = WINDOWS_SECONDS, checks: list[dict] | None = None) -> dict | None:
    """windows_system() in a child process with a memory and time limit; its notes come back with it."""
    try:
        r = subprocess.run([sys.executable, os.path.abspath(__file__), 'windows', root, scratch], capture_output=True,
                           input=json.dumps(checks or []).encode(),
                           timeout=seconds, preexec_fn=_limits(memory), cwd=os.path.dirname(os.path.abspath(__file__)))
    except subprocess.TimeoutExpired:
        notes.append(f'Windows registry not read: parsing took longer than {seconds // 60} minutes')
        return None
    if r.returncode != 0:
        tail = ' '.join((r.stderr or b'').decode('utf-8', 'replace').split())[-300:]
        why = 'out of memory' if 'MemoryError' in tail or r.returncode in (-9, 137) else f'exit {r.returncode}'
        notes.append(f'Windows registry not read ({why}, limit {memory >> 20} MiB): {tail}' if why != 'out of memory'
                     else f'Windows registry not read: parsing needed more than {memory >> 20} MiB')
        return None
    out = json.loads(r.stdout)
    notes.extend(out['notes'])
    return out['system']


# ------------------------------------------------------------------------------------------ entry
def collect(filesystems: list[dict], scratch_base: str, open_hive=Hive, seconds: int = WINDOWS_SECONDS,
            checks: list[dict] | None = None) -> dict:
    """{systems: [...], notes: [...]} for the mounted filesystems ({name, mountpoint, fstype}). A guest
    normally yields one system; a second one (a data disk holding another OS) is reported too. checks (validated by
    checks.validate): their answers come back under 'checks', {id: {holds, detail}}, never in a system."""
    notes: list[str] = []
    systems = []
    answers: dict = {}
    scratch = tempfile.mkdtemp(prefix='inventory-', dir=scratch_base)
    try:
        for fs in filesystems:
            root = fs['mountpoint']
            try:
                if fs.get('fstype') != 'ntfs':
                    s = linux_system(root, notes)
                    for c in (checks or []) if s else []:
                        if c['kind'] == 'config_line' and c['id'] not in answers:
                            answers[c['id']] = checks_mod.config_line(c, root, find_ci)
                elif open_hive is Hive:
                    s = windows_isolated(root, scratch, notes, seconds=seconds, checks=checks)
                else:
                    s = windows_system(root, scratch, notes, open_hive, checks=checks)
                for cid, ans in ((s or {}).pop('_checks', None) or {}).items():
                    answers.setdefault(cid, tuple(ans))
            except Exception as e:                                   # noqa: BLE001 — reported, never fatal
                log.warning('inventory of %s failed', fs['name'], exc_info=True)
                notes.append(f"{fs['name']}: inventory failed ({type(e).__name__}: {e})")
                continue
            if s:
                s['filesystem'] = fs['name']
                systems.append(s)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if not systems and not notes:                                   # a failed read already says why
        notes.append('no operating system found on any filesystem')
    out = {'systems': systems, 'notes': notes}
    if checks:
        out['checks'] = {}
        for c in checks:
            holds, detail = answers.get(c['id'], (None, 'no Windows system read' if c['kind'] == 'registry_value'
                                                   else 'no Linux system read'))
            out['checks'][c['id']] = {'holds': holds, 'detail': detail}
    return out


if __name__ == '__main__' and len(sys.argv) == 4 and sys.argv[1] == 'windows':
    _notes: list[str] = []
    _sys = windows_system(sys.argv[2], sys.argv[3], _notes, checks=json.loads(sys.stdin.read() or '[]'))
    sys.stdout.write(json.dumps({'system': _sys, 'notes': _notes}, default=str))
