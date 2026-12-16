"""
mitigations.py — verified mitigations: checks a "mitigated" mute carries, re-verified on every read of the VM
(plans/PLAN-vuln-scan.md, "Verified mitigations").

A mitigation is what is persisted on the VM's disks, read offline: a service disabled, a firewall rule present and
enabled, a package or program removed (all three in the inventory the scan already has), a registry value or a line
in a configuration file (answered by the proxy: see below). Runtime state is not seen (a service only stopped, a
firewall rule not saved): those are no mitigation anyway, they are gone after a reboot.

Registry values and configuration lines are not in the inventory: returning them would mean returning values from
the guest. The proxy evaluates those checks itself during the read (proxy/checks.py) and answers holds / does not
hold / cannot tell; the answers are kept with the scan (vuln.scans.check_results), keyed by check_key().

  normalize(checks)                     validated checks, or ValueError with what is wrong
  proxy_checks(checks)                  the ones the proxy answers, as sent to it ({id: check_key, ...})
  evaluate(checks, inventory, answers)  (holds: True | False | None, details): None when the read cannot tell
"""
from __future__ import annotations

import hashlib
import json
import re

INVENTORY_KINDS = ('service_disabled', 'firewall_rule', 'absent')
PROXY_KINDS = ('registry_value', 'config_line')
KINDS = INVENTORY_KINDS + PROXY_KINDS
MAX_CHECKS = 5
_NAME = re.compile(r'^[^\x00-\x1f]{1,200}$')
# the same refusals as the proxy's (proxy/checks.py; a test keeps them in step): the admin hears it on saving
_SECRET_VALUE = re.compile(r'passw|secret|credential|privatekey|private_key', re.I)
_SECRET_PATH = re.compile(r'(^|/)(shadow|gshadow|shadow-|gshadow-|opasswd|\.ssh|private|\.gnupg|keytabs?)(/|$)'
                          r'|\.(key|pem|p12|pfx|kdbx|keytab|gpg|asc)$|(^|/)id_[a-z0-9]+$|secret|credential', re.I)


def _registry(c: dict) -> dict:
    key = ' '.join(str(c.get('key') or '').split()).replace('/', '\\')
    m = re.match(r'^(HKEY_LOCAL_MACHINE|HKLM)\\(SOFTWARE|SYSTEM)\\(.+)$', key, re.I)
    if not m or len(key) > 400:
        raise ValueError(r'checks: a registry key under HKLM\SOFTWARE or HKLM\SYSTEM')
    key = f'HKLM\\{m.group(2).upper()}\\{m.group(3).strip(chr(92))}'
    value = str(c.get('value') or '').strip()
    op = c.get('op') or 'equals'
    if op not in ('equals', 'absent') or len(value) > 255 or not _NAME.match(value or 'x'):
        raise ValueError('checks: a registry value name of at most 255 characters, op equals or absent')
    if _SECRET_VALUE.search(value) or _SECRET_VALUE.search(key.rsplit(chr(92), 1)[-1]) \
            or ('winlogon' in key.lower() and value.lower().startswith('default')):
        raise ValueError('checks: registry values that may hold a secret are not checked')
    expect = str(c.get('expect') if c.get('expect') is not None else '').strip()
    if op == 'equals' and not 0 < len(expect) <= 200:
        raise ValueError('checks: the expected registry value (1 to 200 characters)')
    return {'kind': 'registry_value', 'key': key, 'value': value, 'op': op, 'expect': expect if op == 'equals' else ''}


def _config(c: dict) -> dict:
    path = str(c.get('path') or '').strip()
    text = ' '.join(str(c.get('text') or '').split())
    op = c.get('op') or 'present'
    d = path.rsplit('/', 1)[0]
    if not path.startswith('/') or '..' in path.split('/') or len(path) > 300 or not _NAME.match(path) \
            or any(ch in d for ch in '*?['):
        raise ValueError('checks: an absolute file path; only its last part may hold * or ?')
    if _SECRET_PATH.search(path):
        raise ValueError('checks: files that may hold secrets (keys, password files) are not checked')
    if op not in ('present', 'absent') or not 0 < len(text) <= 300:
        raise ValueError('checks: a configuration line of 1 to 300 characters, op present or absent')
    return {'kind': 'config_line', 'path': path, 'text': text, 'op': op}


def normalize(checks) -> list[dict]:
    if not isinstance(checks, list) or not 1 <= len(checks) <= MAX_CHECKS:
        raise ValueError(f'checks: a list of 1 to {MAX_CHECKS}')
    out = []
    for c in checks:
        if not isinstance(c, dict) or c.get('kind') not in KINDS:
            raise ValueError('checks: kind is one of ' + ', '.join(KINDS))
        if c['kind'] == 'registry_value':
            out.append(_registry(c))
            continue
        if c['kind'] == 'config_line':
            out.append(_config(c))
            continue
        name = str(c.get('name') or '').strip()
        if not _NAME.match(name):
            raise ValueError('checks: a name of 1 to 200 characters (service, firewall rule, package or program)')
        out.append({'kind': c['kind'], 'name': name})
    return out


def check_key(c: dict) -> str:
    """The same check on several mutes is asked once and answered once."""
    return hashlib.sha256(json.dumps(c, sort_keys=True).encode()).hexdigest()[:16]


def proxy_checks(checks: list[dict]) -> list[dict]:
    """The checks the proxy answers, as it takes them (id = check_key)."""
    return [dict(c, id=check_key(c)) for c in checks or [] if c.get('kind') in PROXY_KINDS]


def describe(c: dict) -> str:
    if c['kind'] == 'registry_value':
        return f"{c['key']}\\{c['value'] or '(default)'} " + (f"= {c['expect']}" if c['op'] == 'equals' else 'absent')
    if c['kind'] == 'config_line':
        return f"{c['path']}: \"{c['text']}\" {c['op']}"
    return f"{c['kind']} {c['name']}"


def _fw_fields(rule: str) -> dict:
    """A Windows firewall rule as stored: 'v2.30|Action=Block|Active=TRUE|Dir=In|LPort=445|Name=Block SMB|'."""
    out = {}
    for part in (rule or '').split('|'):
        k, sep, v = part.partition('=')
        if sep:
            out.setdefault(k.strip().lower(), v)
    return out


def _check_windows(c: dict, s: dict) -> tuple[bool, str]:
    name = c['name']
    if c['kind'] == 'service_disabled':
        svc = next((x for x in s.get('services') or [] if isinstance(x, dict)
                    and str(x.get('name') or '').lower() == name.lower()), None)
        if svc is None:
            return False, f'service {name} not found (check the name: the service name, not the display name)'
        if svc.get('start') == 4:
            return True, f'service {name} is disabled'
        return False, f'service {name} is not disabled (start type {svc.get("start")})'
    if c['kind'] == 'firewall_rule':
        for r in s.get('firewall') or []:
            f = _fw_fields(str(r.get('rule') or ''))
            if name.lower() in (str(r.get('id') or '').lower(), f.get('name', '').lower()):
                if f.get('active', '').upper() == 'TRUE':
                    return True, f"firewall rule {name} is present and enabled ({r.get('source')})"
                return False, f'firewall rule {name} is present but disabled'
        return False, f'firewall rule {name} not found'
    hit = next((a for a in s.get('apps') or [] if name.lower() in str(a.get('name') or '').lower()), None)
    return (False, f"{hit.get('name')} is installed") if hit else (True, f'no program named {name} installed')


def _check_linux(c: dict, s: dict) -> tuple[bool, str]:
    name = c['name']
    if c['kind'] == 'service_disabled':
        svc = s.get('services') if isinstance(s.get('services'), dict) else {}
        unit = name if '.' in name else f'{name}.service'
        if unit in (svc.get('masked') or []):
            return True, f'{unit} is masked'
        if unit in (svc.get('enabled') or []):
            return False, f'{unit} is enabled'
        return True, f'{unit} is not enabled (masking it is surer: a dependency can still start it)'
    if c['kind'] == 'firewall_rule':
        for f in s.get('firewall') or []:
            if name in (f.get('text') or ''):
                return True, f"found in {f.get('path')}"
        return False, f'no saved firewall configuration contains "{name}"'
    hit = next((p for p in s.get('packages') or [] if p.get('name') == name), None)
    return (False, f"package {name} {hit.get('version') or ''} is installed".replace('  ', ' ')) if hit \
        else (True, f'package {name} is not installed')


def evaluate(checks: list[dict], inventory: dict, answers: dict | None = None) -> tuple[bool | None, list[str]]:
    """Every check must hold on every system it can be checked on. One that does not hold makes the result False;
    otherwise one nobody can answer (no system of its kind, a check the proxy has not answered yet) makes it unknown
    (None), never "does not hold": a partly read VM must not lift a mute."""
    systems = [s for s in (inventory or {}).get('systems') or [] if s.get('kind') in ('windows', 'linux')]
    if not systems:
        return None, ['no operating system was read from this VM']
    details, results = [], []
    for c in checks:
        if c['kind'] in PROXY_KINDS:
            a = (answers or {}).get(check_key(c))
            if a is None:
                results.append(None)
                details.append(f'{describe(c)}: not checked yet (on the next read of the disks)')
            else:
                results.append(a.get('holds'))
                details.append(str(a.get('detail') or describe(c)) + ('' if a.get('holds') is not None else ' (cannot tell)'))
            continue
        for s in systems:
            ok, why = (_check_windows if s['kind'] == 'windows' else _check_linux)(c, s)
            details.append(why)
            results.append(ok)
    holds = False if False in results else None if None in results else True
    return holds, details
