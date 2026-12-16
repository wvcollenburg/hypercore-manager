"""
checks.py — mitigation checks the proxy answers on a mounted guest: a registry value, a configuration line.

HyperCore Manager keeps "mitigated" mutes honest by re-checking what the admin said was done (plans/PLAN-vuln-scan.md,
"Verified mitigations"). Services, firewall rules and removed programs are in the inventory already; a registry value
or a line in a configuration file is not, and putting them there would mean returning values from the guest.
So the proxy evaluates these checks itself and answers per check only: holds / does not hold / cannot tell, with a
fixed reason ("value differs", "file not found"), never the value it read.

The answers are an oracle all the same: a compromised HCM could ask "does this value equal X?" again and again. On an
ordinary VM that gains nothing (file-level recovery reads the files outright); on an encrypted VM read with stored
keys it would be the only way in. Hence: whole-value / whole-line equality only (no patterns), at most MAX_PER_READ
checks per read (each read is a snapshot, so guessing is slow), and values and files that hold secrets are refused.

  registry_value  {key: 'HKLM\\SOFTWARE\\...' | 'HKLM\\SYSTEM\\CurrentControlSet\\...', value: name ('' = default),
                   op: 'equals' | 'absent', expect: text or number (equals)}
  config_line     {path: '/etc/ssh/sshd_config' (last component may hold * ?), text: 'PermitRootLogin no',
                   op: 'present' | 'absent'}; compared per non-comment line, whitespace collapsed, case ignored
"""
from __future__ import annotations

import fnmatch
import os
import re

MAX_PER_READ = 25
MAX_FILES = 50
MAX_FILE = 1 << 20
KINDS = ('registry_value', 'config_line')

_HIVES = {'software': 'software', 'system': 'system'}
_SECRET_VALUE = re.compile(r'passw|secret|credential|privatekey|private_key', re.I)
_SECRET_PATH = re.compile(r'(^|/)(shadow|gshadow|shadow-|gshadow-|opasswd|\.ssh|private|\.gnupg|keytabs?)(/|$)'
                          r'|\.(key|pem|p12|pfx|kdbx|keytab|gpg|asc)$|(^|/)id_[a-z0-9]+$|secret|credential',
                          re.I)


class CheckError(ValueError):
    """A check the proxy will not answer (refused before anything is read)."""


def _key_parts(key: str) -> tuple[str, str]:
    k = str(key or '').strip().replace('/', '\\')
    k = re.sub(r'^(HKEY_LOCAL_MACHINE|HKLM)\\', '', k, flags=re.I)
    hive, _, rest = k.partition('\\')
    if hive.lower() not in _HIVES or not rest or len(k) > 400 or any(ord(c) < 32 for c in k):
        raise CheckError(r'registry key must be under HKLM\SOFTWARE or HKLM\SYSTEM')
    return _HIVES[hive.lower()], '\\' + rest.strip('\\')


def validate(c: dict) -> dict:
    """A check as HCM sends it, normalised; raises CheckError (also for values and files that hold secrets)."""
    if not isinstance(c, dict) or c.get('kind') not in KINDS:
        raise CheckError('kind must be registry_value or config_line')
    cid = str(c.get('id') or '')[:64]
    if c['kind'] == 'registry_value':
        hive, path = _key_parts(c.get('key'))
        value = str(c.get('value') or '').strip()
        op = c.get('op') or 'equals'
        if op not in ('equals', 'absent') or len(value) > 255:
            raise CheckError('registry check: op equals or absent, a value name of at most 255 characters')
        if _SECRET_VALUE.search(value) or _SECRET_VALUE.search(path.rsplit('\\', 1)[-1]) or 'winlogon' in path.lower() \
                and value.lower().startswith('default'):
            raise CheckError('registry values that may hold a secret are not checked')
        expect = str(c.get('expect') if c.get('expect') is not None else '').strip()
        if op == 'equals' and not 0 < len(expect) <= 200:
            raise CheckError('registry check: the expected value (1 to 200 characters)')
        return {'id': cid, 'kind': 'registry_value', 'hive': hive, 'path': path, 'value': value, 'op': op, 'expect': expect}
    path = str(c.get('path') or '').strip()
    text = ' '.join(str(c.get('text') or '').split())
    op = c.get('op') or 'present'
    if not path.startswith('/') or '..' in path.split('/') or len(path) > 300 or any(ord(ch) < 32 for ch in path) \
            or any(ch in os.path.dirname(path) for ch in '*?['):
        raise CheckError('configuration check: an absolute path; only its last part may hold * or ?')
    if _SECRET_PATH.search(path):
        raise CheckError('files that may hold secrets (keys, password files) are not checked')
    if op not in ('present', 'absent') or not 0 < len(text) <= 300:
        raise CheckError('configuration check: op present or absent, a line of 1 to 300 characters')
    return {'id': cid, 'kind': 'config_line', 'path': path, 'text': text, 'op': op}


def _same(v, expect: str) -> bool:
    if isinstance(v, bool):
        v = int(v)
    if isinstance(v, int):
        for base in (0, 10):            # 0: 4, 0x4; 10: 04 (which base 0 refuses)
            try:
                return v == int(expect.strip(), base)
            except ValueError:
                pass
        return False
    if isinstance(v, (bytes, bytearray)):
        return v.hex().lower() == expect.lower().replace(' ', '')
    if isinstance(v, list):
        return [str(x).strip().lower() for x in v] == [x.strip().lower() for x in expect.split(',')]
    return str(v).strip().lower() == expect.lower()


def registry(c: dict, hives: dict, control_set: str) -> tuple[bool | None, str]:
    """(holds, reason) against opened SOFTWARE / SYSTEM hives (objects with values(path) -> dict | None)."""
    path = re.sub(r'^\\CurrentControlSet(?=\\|$)', lambda m: control_set, c['path'], flags=re.I) if c['hive'] == 'system' else c['path']
    vals = hives[c['hive']].values(path)
    where = f"HKLM\\{c['hive'].upper()}{c['path']}" + (f"\\{c['value']}" if c['value'] else ' (default)')
    if vals is None:
        return (True, f'{where}: key not present') if c['op'] == 'absent' else (False, f'{where}: key not found')
    hit = next((k for k in vals if str(k).lower() == c['value'].lower()), None)
    if c['op'] == 'absent':
        return (False, f'{where}: value present') if hit is not None else (True, f'{where}: value not present')
    if hit is None:
        return False, f'{where}: value not found'
    return (True, f'{where} = {c["expect"]}') if _same(vals[hit], c['expect']) else (False, f'{where}: value differs from {c["expect"]}')


def _files(root: str, path: str, find) -> list[str]:
    d, name = os.path.split(path)
    if not any(ch in name for ch in '*?['):
        p = find(root, path)
        return [p] if p and os.path.isfile(p) else []
    base = find(root, d)
    if not base or not os.path.isdir(base):
        return []
    return [os.path.join(base, n) for n in sorted(os.listdir(base))[:2000]
            if fnmatch.fnmatchcase(n, name) and os.path.isfile(os.path.join(base, n)) and not os.path.islink(os.path.join(base, n))][:MAX_FILES]


def config_line(c: dict, root: str, find) -> tuple[bool | None, str]:
    """(holds, reason): a non-comment line equal to the text (whitespace collapsed, case ignored) in the file(s).
    A missing file cannot tell: a typo in the path must not make "absent" hold."""
    files = _files(root, c['path'], find)
    if not files:
        return None, f"{c['path']}: file not found"
    want = c['text'].lower()
    found = None
    for f in files:
        try:
            if os.path.getsize(f) > MAX_FILE:
                return None, f"{c['path']}: a file larger than {MAX_FILE >> 20} MiB"
            with open(f, 'r', encoding='utf-8', errors='replace') as fh:
                for line in fh:
                    s = ' '.join(line.split())
                    if s and not s.startswith(('#', ';')) and s.lower() == want:
                        found = os.path.basename(f)
                        break
        except OSError:
            return None, f"{c['path']}: not readable"
        if found:
            break
    if c['op'] == 'present':
        return (True, f"{c['path']}: line present") if found else (False, f"{c['path']}: line not present")
    return (False, f"{c['path']}: line present") if found else (True, f"{c['path']}: line not present")
