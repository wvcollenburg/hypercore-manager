"""
keystore.py — write-only store of unlock keys for the vulnerability scan.

BitLocker recovery passwords and LUKS passphrases live here, on the proxy VM, encrypted at rest. HyperCore
Manager can add, replace and delete them and list what is there (key ID, a hint, when added and last used),
but no route ever returns a key: a compromised HCM can use a stored key only to have a VM's installed
software listed, never to read its files.

- BitLocker keys are found by their key ID (the recovery-password protector's GUID that every volume carries
  in its metadata and that AD, Entra and manage-bde list the key under): no VM mapping, so renames and restores
  on another cluster do not matter.
- LUKS has no such ID: a passphrase is stored per VM (its UUID) and the VM's keys are tried in turn.

Only a proxy VM holds a store. The proxy in HCM's own compose stack runs on the same machine as HCM, so a
store there would sit next to what it protects against (PROXY_KEYSTORE=off; every route says why).

The proxy VM is never backed up (HCM refuses it), so the keys exist only here: a replaced proxy gets its keys
entered or imported again, by design. The file key sits next to the store; encryption keeps the keys out of a
copied data directory or a support bundle that picks up a stray file, not out of a root shell on the proxy.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import threading
import time
import uuid

from cryptography.fernet import Fernet, InvalidToken

log = logging.getLogger('proxy.keystore')

STORE_FILE = 'keystore.enc'
KEY_FILE = 'keystore.key'
MAX_KEYS = 20000
MAX_SECRET = 512
MAX_COMMENT = 200
MAX_CSV_BYTES = 4 << 20
MAX_CSV_LINES = 20000
DISABLED = ('this is the proxy inside HyperCore Manager\'s own stack: stored keys need a separate proxy VM, '
            'so that the keys never sit on the machine that runs HyperCore Manager')

_GUID = re.compile(r'^\{?([0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12})\}?$')
_RECOVERY = re.compile(r'^\d{6}(-\d{6}){7}$')

# column names the CSV import accepts (lower case, spaces/underscores/dashes removed)
_COL_KEY_ID = {'keyid', 'id', 'recoverykeyid', 'passwordid', 'protectorid', 'msfverecoveryguid', 'recoveryguid', 'bitlockerkeyid'}
_COL_PASSWORD = {'password', 'recoverypassword', 'recoverykey', 'key', 'msfverecoverypassword', 'bitlockerrecoverypassword'}
_COL_VM = {'vm', 'vmuuid', 'uuid', 'vmname', 'name'}
_COL_PASSPHRASE = {'passphrase', 'lukspassphrase', 'lukskey'}
_COL_COMMENT = {'comment', 'description', 'note', 'computer', 'computername', 'device', 'devicename'}


class KeyStoreDisabled(RuntimeError):
    """This proxy holds no keys (the proxy in HCM's own stack)."""


class KeyStoreError(ValueError):
    """A request the store refuses (shown to the admin as is; never contains a key)."""


def normal_key_id(text) -> str | None:
    m = _GUID.match(str(text or '').strip())
    return m.group(1).upper() if m else None


def valid_recovery_password(text) -> bool:
    """A BitLocker recovery password: 8 groups of 6 digits, each a multiple of 11 below 11 * 65536."""
    s = str(text or '').strip()
    if not _RECOVERY.match(s):
        return False
    return all(int(g) % 11 == 0 and int(g) // 11 < 65536 for g in s.split('-'))


def _hint(kind: str, secret: str) -> str:
    """What the list shows of a key: the last group of a recovery password, the length of a passphrase."""
    return '…' + secret[-6:] if kind == 'bitlocker' else f'{len(secret)} characters'


def _vm_ref(text) -> str | None:
    s = str(text or '').strip()
    try:
        return str(uuid.UUID(s))
    except ValueError:
        return None


class KeyStore:
    def __init__(self, data_dir: str, enabled: bool = True):
        self.enabled = enabled
        self.path = os.path.join(data_dir, STORE_FILE)
        self.key_path = os.path.join(data_dir, KEY_FILE)
        self._lock = threading.Lock()
        self._fernet = None
        self._entries: list[dict] | None = None

    # ------------------------------------------------------------------ storage
    def _f(self) -> Fernet:
        if self._fernet is None:
            if not os.path.exists(self.key_path):
                os.makedirs(os.path.dirname(self.key_path), exist_ok=True)
                fd = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, 'wb') as fh:
                    fh.write(Fernet.generate_key())
            with open(self.key_path, 'rb') as fh:
                self._fernet = Fernet(fh.read().strip())
        return self._fernet

    def _load(self) -> list[dict]:
        if self._entries is None:
            if not os.path.exists(self.path):
                self._entries = []
            else:
                with open(self.path, 'rb') as fh:
                    try:
                        self._entries = json.loads(self._f().decrypt(fh.read()))
                    except InvalidToken as e:
                        raise KeyStoreError('the key store cannot be decrypted (its file key was replaced); '
                                            'delete it and enter the keys again') from e
        return self._entries

    def _save(self) -> None:
        data = self._f().encrypt(json.dumps(self._entries).encode())
        tmp = self.path + '.tmp'
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'wb') as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    def _check(self) -> None:
        if not self.enabled:
            raise KeyStoreDisabled(DISABLED)

    # ------------------------------------------------------------------ admin
    @staticmethod
    def _public(e: dict) -> dict:
        return {k: e.get(k) for k in ('id', 'kind', 'key_id', 'vm', 'hint', 'comment', 'added', 'replaced', 'last_used')}

    def list(self) -> list[dict]:
        self._check()
        with self._lock:
            return [self._public(e) for e in self._load()]

    def summary(self) -> dict:
        """For /identity: whether this proxy can hold keys and how many it holds (no IDs)."""
        if not self.enabled:
            return {'enabled': False}
        try:
            with self._lock:
                entries = self._load()
            return {'enabled': True, 'bitlocker': sum(e['kind'] == 'bitlocker' for e in entries),
                    'luks': sum(e['kind'] == 'luks' for e in entries)}
        except (OSError, KeyStoreError) as e:
            return {'enabled': True, 'error': str(e)}

    @staticmethod
    def validate(item: dict) -> dict:
        """One key as the API or a CSV line gives it, checked and normalised; raises KeyStoreError."""
        kind = str(item.get('kind') or '').strip().lower()
        secret = str(item.get('secret') or '').strip()
        comment = ' '.join(str(item.get('comment') or '').split())[:MAX_COMMENT] or None
        if kind == 'bitlocker':
            key_id = normal_key_id(item.get('key_id'))
            if not key_id:
                raise KeyStoreError('key ID is not a GUID (as manage-bde, AD or Entra show it)')
            if not valid_recovery_password(secret):
                raise KeyStoreError('not a BitLocker recovery password (8 groups of 6 digits, each a multiple of 11)')
            return {'kind': kind, 'key_id': key_id, 'vm': None, 'secret': secret, 'comment': comment}
        if kind == 'luks':
            vm = _vm_ref(item.get('vm'))
            if not vm:
                raise KeyStoreError('a LUKS passphrase needs the VM\'s UUID')
            if not secret or len(secret) > MAX_SECRET or any(c in secret for c in '\r\n\0'):
                raise KeyStoreError(f'passphrase must be 1-{MAX_SECRET} characters on one line')
            return {'kind': kind, 'key_id': None, 'vm': vm, 'secret': secret, 'comment': comment}
        raise KeyStoreError("kind must be 'bitlocker' or 'luks'")

    def _put_locked(self, k: dict, now: float) -> str:
        """Add or replace one validated key: 'added' | 'replaced' | 'unchanged'."""
        entries = self._load()
        for e in entries:
            same = (e['kind'] == 'bitlocker' and e['key_id'] == k['key_id']) if k['kind'] == 'bitlocker' \
                else (e['kind'] == 'luks' and e['vm'] == k['vm'] and e['secret'] == k['secret'])
            if same:
                if e['secret'] == k['secret'] and (k['comment'] is None or e.get('comment') == k['comment']):
                    return 'unchanged'
                e.update(secret=k['secret'], hint=_hint(k['kind'], k['secret']), replaced=now)
                if k['comment'] is not None:
                    e['comment'] = k['comment']
                return 'replaced'
        if len(entries) >= MAX_KEYS:
            raise KeyStoreError(f'the store holds {MAX_KEYS} keys, the most it takes')
        entries.append({'id': uuid.uuid4().hex, **k, 'hint': _hint(k['kind'], k['secret']),
                        'added': now, 'replaced': None, 'last_used': None})
        return 'added'

    def put(self, item: dict) -> dict:
        """Add one key (a BitLocker key with a known key ID replaces it). Returns the entry without the key."""
        self._check()
        k = self.validate(item)
        with self._lock:
            result = self._put_locked(k, time.time())
            if result != 'unchanged':
                self._save()
            entry = next(e for e in self._load() if (e['key_id'] == k['key_id'] if k['kind'] == 'bitlocker'
                                                      else e['vm'] == k['vm'] and e['secret'] == k['secret']))
        log.info('key store: %s key %s %s', k['kind'], k['key_id'] or k['vm'], result)
        return {'result': result, 'key': self._public(entry)}

    def delete(self, entry_id: str) -> bool:
        self._check()
        with self._lock:
            entries = self._load()
            keep = [e for e in entries if e['id'] != entry_id]
            if len(keep) == len(entries):
                return False
            self._entries = keep
            self._save()
        log.info('key store: entry %s deleted', entry_id)
        return True

    # ------------------------------------------------------------------ CSV import
    @staticmethod
    def _col(name: str) -> str:
        return re.sub(r'[\s_\-.]', '', (name or '').strip().lower())

    def import_csv(self, text: str, dry_run: bool = True, vm_names: dict | None = None) -> dict:
        """Import keys from a spreadsheet export. Per line: imported / replaced / unchanged / invalid / duplicate,
        with the line number and the key ID (or VM), never the key. vm_names maps a VM name (lower case) to its
        UUID, for LUKS lines that name the VM instead (HCM sends the cluster's names; ambiguous names are left out)."""
        self._check()
        if len(text.encode('utf-8', 'replace')) > MAX_CSV_BYTES:
            raise KeyStoreError(f'the file is larger than {MAX_CSV_BYTES >> 20} MiB')
        text = text.lstrip('﻿')
        try:
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=',;\t')
        except csv.Error:
            dialect = csv.excel
        rows = csv.reader(io.StringIO(text), dialect)
        header = next(rows, None)
        if not header:
            raise KeyStoreError('the file is empty')
        cols = [self._col(h) for h in header]

        def find(names):
            return next((i for i, c in enumerate(cols) if c in names), None)
        i_id, i_pw, i_vm, i_pp, i_cm = (find(_COL_KEY_ID), find(_COL_PASSWORD), find(_COL_VM),
                                        find(_COL_PASSPHRASE), find(_COL_COMMENT))
        if i_pw is None and i_pp is None:
            raise KeyStoreError('no key column found: name it "Password" / "Recovery password" (BitLocker, with '
                                'a "Key ID" / "ID" column) or "Passphrase" (LUKS, with a "VM" column)')
        names = {str(k).strip().lower(): v for k, v in (vm_names or {}).items()}
        report, seen, counts = [], set(), {}
        now = time.time()

        def cell(row, i):
            return row[i].strip() if i is not None and i < len(row) else ''

        with self._lock:
            before = json.dumps(self._load())
            for n, row in enumerate(rows, start=2):
                if n > MAX_CSV_LINES + 1:
                    raise KeyStoreError(f'more than {MAX_CSV_LINES} lines')
                if not any(c.strip() for c in row):
                    continue
                pw, pp = cell(row, i_pw), cell(row, i_pp)
                item = {'comment': cell(row, i_cm)}
                if pp:
                    vm = cell(row, i_vm)
                    item.update(kind='luks', secret=pp, vm=_vm_ref(vm) or names.get(vm.lower()) or vm)
                    ref = item['vm'] or '?'
                else:
                    item.update(kind='bitlocker', secret=pw, key_id=cell(row, i_id))
                    ref = normal_key_id(item['key_id']) or cell(row, i_id)[:40] or '?'
                line = {'line': n, 'ref': ref}
                try:
                    if item['kind'] == 'luks' and not _vm_ref(item['vm']):
                        raise KeyStoreError('no VM with that name on this cluster (or more than one): use its UUID')
                    k = self.validate(item)
                    ident = (k['kind'], k['key_id'] or k['vm'], k['secret'] if k['kind'] == 'luks' else '')
                    if ident in seen:
                        line['result'] = 'duplicate'
                    else:
                        seen.add(ident)
                        r = self._put_locked(k, now)
                        line['result'] = {'added': 'imported'}.get(r, r)
                except KeyStoreError as e:
                    line.update(result='invalid', reason=str(e))
                counts[line['result']] = counts.get(line['result'], 0) + 1
                report.append(line)
            if dry_run:
                self._entries = json.loads(before)
            elif counts.get('imported') or counts.get('replaced'):
                self._save()
        log.info('key store: CSV %s: %s', 'dry run' if dry_run else 'import', counts)
        return {'dry_run': dry_run, 'counts': counts, 'lines': report}

    # ------------------------------------------------------------------ use (scan only)
    def keys_for(self, key_ids: list[str] | None = None, vm: str | None = None) -> list[str]:
        """The keys to try on a volume: BitLocker by its key IDs, LUKS by the VM. Marks them used."""
        if not self.enabled:
            return []
        ids = {normal_key_id(k) for k in key_ids or []} - {None}
        vm = _vm_ref(vm)
        now = time.time()
        out = []
        with self._lock:
            try:
                entries = self._load()
            except (OSError, KeyStoreError):
                log.warning('key store unreadable', exc_info=True)
                return []
            for e in entries:
                if (e['kind'] == 'bitlocker' and e['key_id'] in ids) or (e['kind'] == 'luks' and vm and e['vm'] == vm):
                    out.append(e['secret'])
                    e['last_used'] = now
            if out:
                try:
                    self._save()
                except OSError:
                    log.warning('key store: last-used not saved', exc_info=True)
        return out
