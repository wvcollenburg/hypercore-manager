"""
mounts.py — mount a restore point read-only for file-level recovery.

For every disk image of a point:
  nbd (read-only)  ->  partitions from sfdisk  ->  read-only loop device per partition
  ->  device-mapper snapshot with a sparse copy-on-write file (so journal replay, NTFS logs
      and LVM metadata changes never reach the backup)  ->  mount read-only
LVM physical volumes are imported under a temporary volume-group name (vgimportclone on the
COW device), so a guest whose root VG has the same name as the proxy's own does not collide.
BitLocker and LUKS volumes are opened read-only with cryptsetup when the request carries a key
(a BitLocker recovery password or a LUKS passphrase; several keys are tried in turn). Keys go to
cryptsetup on stdin, are never logged or kept, and live only as long as the mount request.

Everything that touches the system goes through `run` (injectable), so the planning and the
browse/zip logic are unit-tested without root; the real thing is exercised on the lab proxy.
"""
from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import re
import shutil
import stat
import struct
import subprocess
import threading
import time
import uuid as uuidlib
import zipfile
import zlib
from contextlib import ExitStack

import devices
import manifest

log = logging.getLogger('proxy.mounts')
SECTOR = 512
# blkid TYPE -> (cryptsetup --type, name shown to the admin)
_ENCRYPTED = {'bitlocker': ('bitlk', 'BitLocker'), 'crypto_luks': ('luks', 'LUKS')}
# partitions that hold no filesystem by design: not worth a "not mounted" line
_EMPTY_BY_DESIGN = {'e3c9e316-0b5c-4db8-817d-f92df00215ae': 'Microsoft reserved partition',
                    '21686148-6449-6e6f-744e-656564454649': 'BIOS boot partition'}
_FS_OPTS = {
    'ext4': ('ext4', 'ro,noload'), 'ext3': ('ext4', 'ro,noload'), 'ext2': ('ext2', 'ro'),
    'xfs': ('xfs', 'ro,norecovery,nouuid'), 'btrfs': ('btrfs', 'ro'), 'vfat': ('vfat', 'ro'),
    'ntfs': ('ntfs3', 'ro'), 'exfat': ('exfat', 'ro'),
}


def _run(cmd, check=True, timeout=600, run=subprocess.run):
    r = run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and getattr(r, 'returncode', 0):
        raise RuntimeError(f'{" ".join(cmd)} failed ({r.returncode}): {(r.stderr or r.stdout or "").strip()[:300]}')
    return (r.stdout or '').strip()


def partitions_from_sfdisk(sfdisk_json: str, device: str, device_size: int) -> list[dict]:
    """[{name, start_bytes, size_bytes}] from `sfdisk --json`; a disk without a table is one
    whole-device 'partition'."""
    try:
        parts = json.loads(sfdisk_json).get('partitiontable', {}).get('partitions', [])
    except (ValueError, AttributeError):
        parts = []
    out = []
    for i, p in enumerate(parts, 1):
        size = int(p.get('size', 0)) * SECTOR
        if size <= 0:
            continue
        out.append({'name': f'p{i}', 'start_bytes': int(p.get('start', 0)) * SECTOR, 'size_bytes': size, 'type': p.get('type')})
    if not out:
        out.append({'name': 'disk', 'start_bytes': 0, 'size_bytes': device_size, 'type': None})
    return out


def protective_only(sfdisk_json: str) -> bool:
    """An MBR whose only entry is the 0xEE placeholder of a GPT disk: sfdisk fell back to it because
    it could not use the GPT itself."""
    try:
        t = json.loads(sfdisk_json).get('partitiontable', {})
    except (ValueError, AttributeError):
        return False
    parts = t.get('partitions') or []
    return t.get('label') == 'dos' and len(parts) == 1 and str(parts[0].get('type', '')).lower() in ('ee', '0xee')


def parse_gpt(header: bytes, read, device_size: int) -> list[dict] | None:
    """Partitions from a primary GPT header whose checksums hold, for a disk sfdisk refused. sfdisk
    also checks the header against the device size, and an image shorter than the disk it came from
    (a point written before disk images got the guest's full size) fails that check although every
    partition is inside it. read(offset, length) -> bytes. Partitions that do not fit are left out.
    None when the header or its partition array is not valid."""
    if len(header) < 92 or header[:8] != b'EFI PART':
        return None
    hsize, hcrc = struct.unpack_from('<II', header, 12)
    if not 92 <= hsize <= len(header):
        return None
    if zlib.crc32(header[:16] + b'\0\0\0\0' + header[20:hsize]) & 0xffffffff != hcrc:
        return None
    elba, count, esize, ecrc = struct.unpack_from('<QIII', header, 72)
    if not (128 <= esize <= 4096 and 0 < count <= 1024):
        return None
    entries = read(elba * SECTOR, count * esize)
    if len(entries) != count * esize or zlib.crc32(entries) & 0xffffffff != ecrc:
        return None
    out = []
    for i in range(count):
        e = entries[i * esize:(i + 1) * esize]
        if not e[:16].strip(b'\0'):
            continue
        first, last = struct.unpack_from('<QQ', e, 32)
        start, size = first * SECTOR, (last - first + 1) * SECTOR
        if last >= first and start + size <= device_size:
            out.append({'name': f'p{len(out) + 1}', 'start_bytes': start, 'size_bytes': size,
                        'type': str(uuidlib.UUID(bytes_le=bytes(e[:16])))})
    return out


def describe_sector(data: bytes) -> str:
    """What a sector holds, in a few words: a GPT header, zeros, or its first bytes."""
    if not data:
        return 'unreadable'
    if data[:8] == b'EFI PART':
        return 'a GPT header (EFI PART)'
    if not data.strip(b'\x00'):
        return 'zeros'
    return 'other data: ' + data[:16].hex(' ')


def parse_blkid(text: str) -> dict:
    """`blkid -o export` -> {TYPE, LABEL, UUID, ...}"""
    out = {}
    for line in text.splitlines():
        if '=' in line:
            k, _, v = line.partition('=')
            out[k.strip()] = v.strip()
    return out


class Mount:
    def __init__(self, mid: str, root: str):
        self.id = mid
        self.root = root                     # directory under which filesystems are mounted
        self.filesystems: list[dict] = []    # {name, fstype, mountpoint, label, size_bytes}
        self.skipped: list[dict] = []        # {name, reason}: partitions and volumes that were not mounted
        self.locked: list[dict] = []         # {name, kind, reason}: encrypted volumes no key opened
        self.keys: list[str] = []            # unlock keys, only while mounting (cleared afterwards)
        # the scan's mounts may unlock with the proxy's stored keys (key store): such a mount serves the
        # inventory only, never a directory listing or a file, whoever asks
        self.stored_keys_vm: str | None = None
        self.inventory_only = False
        self.cleanup: list[list[str]] = []   # commands to run in reverse on unmount
        self.stack = ExitStack()             # keeps nbd attachments alive
        self.created = time.time()
        self.last_used = time.time()
        self.lock = threading.Lock()
        self.streams = 0                     # downloads (file, zip, ISO) reading from this mount right now
        self.unmount_requested = False       # unmount refused while busy: the sweep does it once the downloads end

    def touch(self):
        self.last_used = time.time()

    def public(self) -> dict:
        return {'id': self.id, 'filesystems': [{k: v for k, v in f.items() if k != 'mountpoint'} for f in self.filesystems],
                'skipped': self.skipped, 'locked': self.locked, 'created': self.created, 'last_used': self.last_used}

    def skip(self, name: str, reason: str) -> None:
        reason = ' '.join(reason.split())            # tool output spans lines; the error is one line
        log.warning('%s not mounted: %s', name, reason)
        self.skipped.append({'name': name, 'reason': reason})


def parse_bitlk_dump(text: str) -> dict:
    """From `cryptsetup bitlkDump`: the key IDs of the recovery-password protectors (what AD, Entra and
    Intune list a recovery key under) and the volume description Windows wrote (computer, drive, date)."""
    out = {'key_ids': [], 'description': None}
    guid = None
    in_slots = False
    for raw in (text or '').splitlines():
        line = raw.strip()
        if line.lower().startswith('description:'):
            out['description'] = line.split(':', 1)[1].strip() or None
        elif line.lower().startswith('keyslots:'):
            in_slots = True
        elif in_slots and line.lower().startswith('guid:'):
            guid = line.split(':', 1)[1].strip().upper()
        elif in_slots and line.lower().startswith('protection:') and 'recovery' in line.lower() and guid:
            if guid not in out['key_ids']:
                out['key_ids'].append(guid)
    return out


class MountBusy(RuntimeError):
    """The mount is still being read by a download."""


class InventoryOnly(PermissionError):
    """A mount opened with the proxy's stored keys: the scan reads its inventory, nobody browses it."""


class LockedVolumes(RuntimeError):
    """Nothing could be mounted but there are encrypted volumes a key would open."""
    def __init__(self, msg: str, locked: list[dict]):
        super().__init__(msg)
        self.locked = locked


def no_filesystem_error(skipped: list[dict], limit: int = 900) -> str:
    """The error of a point in which nothing could be mounted, with the reason per partition, so the
    cause reaches the dashboard without a login on the proxy."""
    msg = 'no mountable filesystem found in this point'
    if skipped:
        why = '; '.join(f"{s['name']}: {s['reason']}" for s in skipped)
        msg += f' ({why[:limit] + "…" if len(why) > limit else why})'
    return msg


def _resolve_in_root(root: str, parts: list[str], max_links: int = 40) -> str:
    """root/parts with every symbolic link resolved the way the guest would resolve it: a relative target
    from the link's own directory, an absolute target from the filesystem's own root, and '..' never above
    that root. The files are a guest's: a link to /etc/shadow, /proc/self/environ or the proxy's mount
    directory must lead into the backup, never into the proxy (which is what following it with the
    kernel's resolver does, since the proxy's root is the root)."""
    cur: list[str] = []
    todo = [p for p in parts]
    links = 0
    while todo:
        p = todo.pop(0)
        if p in ('', '.'):
            continue
        if p == '..':
            if cur:
                cur.pop()
            continue
        full = os.path.join(root, *cur, p)
        if os.path.islink(full):
            links += 1
            if links > max_links:
                raise FileNotFoundError('too many levels of symbolic links')
            target = os.readlink(full)
            if target.startswith('/'):
                cur = []
            todo = [x for x in target.split('/') if x] + todo
            continue
        cur.append(p)
    return os.path.join(root, *cur) if cur else root


class MountManager:
    def __init__(self, cfg, backend, mounter, run=subprocess.run, idle_seconds: int = 1800, keystore=None):
        self.cfg, self.backend, self.mounter, self.run = cfg, backend, mounter, run
        self.keystore = keystore
        self.idle_seconds = idle_seconds
        self.mounts: dict[str, Mount] = {}
        self._lock = threading.Lock()
        self.base = os.path.join(cfg.data_dir, 'flr')
        os.makedirs(self.base, exist_ok=True)

    # ------------------------------------------------------------------ mount
    def mount(self, target: dict, chain_dir: str, seq: int, keys: list[str] | None = None) -> Mount:
        root = self.mounter.acquire(target['uri'], target.get('username'), target.get('password'))
        mid = uuidlib.uuid4().hex[:12]
        m = Mount(mid, os.path.join(self.base, mid))
        m.keys = [k.strip() for k in (keys or []) if k and k.strip()]
        os.makedirs(m.root, exist_ok=True)
        m.cleanup.append(['__release_target__', target['uri']])
        try:
            cdir = os.path.join(root, chain_dir)
            chain = manifest.load_chain(cdir)
            point = next((p for p in chain['points'] if p['seq'] == int(seq)), None)
            if not point:
                raise RuntimeError(f'point {seq} not found')
            pm = manifest.read_json(os.path.join(cdir, point['dir'], manifest.POINT_FILE)) or {}
            disks = [d for d in pm.get('devices', []) if d.get('type', 'VIRTIO_DISK') not in ('NVRAM', 'VTPM')]
            if not disks:
                raise RuntimeError('the point has no disk images')
            for di, d in enumerate(disks, 1):
                image = os.path.join(cdir, point['dir'], d['file'])
                dev = m.stack.enter_context(self.backend.open_readonly(image))
                self._attach_disk(m, dev, f'disk{di}', int(d.get('size') or 0))
            self._require_filesystems(m)
        except Exception:
            m.keys = []
            self._teardown(m)
            raise
        return self._register(m, 'point mounted')

    def mount_devices(self, device_uuids: list[str], keys: list[str] | None = None, wait_seconds: float = 120,
                      stored_keys_vm: str | None = None) -> Mount:
        """Mount the disks of a snapshot that the backup service cloned (read-only) onto this proxy's VM,
        found by their uuid as /dev/disk/by-id/virtio-<uuid[:8]>. Same pipeline as a point: every partition
        behind a private copy-on-write view, so nothing is ever written to the clone. Used by the
        vulnerability scan, which reads a VM's inventory straight from a fresh snapshot.

        stored_keys_vm: the VM the clones belong to, to unlock with the key store (BitLocker by key ID, LUKS
        by this VM). Such a mount is inventory-only from the start, whether a stored key was needed or not."""
        mid = uuidlib.uuid4().hex[:12]
        m = Mount(mid, os.path.join(self.base, mid))
        m.keys = [k.strip() for k in (keys or []) if k and k.strip()]
        if stored_keys_vm:
            m.stored_keys_vm, m.inventory_only = stored_keys_vm, True
        os.makedirs(m.root, exist_ok=True)
        try:
            if not device_uuids:
                raise RuntimeError('no devices given')
            for di, u in enumerate(device_uuids, 1):
                dev = devices.wait_for_device(u, wait_seconds, getattr(self.cfg, 'dev_dir', '/dev'))
                if devices.is_read_only(dev) is False:
                    # a writable clone would still be safe behind the COW view, but the backup service
                    # always clones read-only: anything else means the wrong device
                    raise RuntimeError(f'device {u[:8]} is writable; scan clones must be attached read-only')
                self._attach_disk(m, dev, f'disk{di}', devices.device_size(dev))
            self._require_filesystems(m)
        except Exception:
            m.keys = []
            self._teardown(m)
            raise
        return self._register(m, 'devices mounted')

    @staticmethod
    def _require_filesystems(m: Mount) -> None:
        if not m.filesystems:
            if m.locked:
                raise LockedVolumes('encrypted volume(s) need a key: ' + ', '.join(
                    f"{v['name']} ({v['kind']}{'' if v['reason'] == 'key needed' else ': ' + v['reason']})" for v in m.locked), m.locked)
            raise RuntimeError(no_filesystem_error(m.skipped))

    def _register(self, m: Mount, what: str) -> Mount:
        m.keys = []
        with self._lock:
            self.mounts[m.id] = m
        log.info(what, extra={'mount': m.id, 'filesystems': [f['name'] for f in m.filesystems]})
        return m

    def _attach_disk(self, m: Mount, dev: str, disk_name: str, size_hint: int) -> None:
        size = int(_run(['blockdev', '--getsize64', dev], run=self.run) or size_hint or 0) if os.path.exists(dev) else size_hint
        r = self.run(['sfdisk', '--json', dev], capture_output=True, text=True, timeout=600)
        table, warnings = (r.stdout or '').strip(), ' '.join((r.stderr or '').split())[:300]
        if protective_only(table):
            # the GPT is there (the MBR says so) but sfdisk would not use it: read it ourselves
            parts = parse_gpt(self._read(dev, SECTOR, SECTOR), lambda off, n: self._read(dev, off, n), size)
            if not parts:
                m.skip(disk_name, 'only the protective MBR of a GPT disk could be read; sector 1 holds '
                                  f'{describe_sector(self._sector(dev, 1))}, sector size {self._sector_size(dev)}'
                                  + (f'; sfdisk: {warnings}' if warnings else ''))
                return
            log.info('%s: GPT read directly (sfdisk refused it%s)', disk_name, f': {warnings}' if warnings else '')
        else:
            parts = partitions_from_sfdisk(table, dev, size)
        whole = len(parts) == 1 and parts[0]['name'] == 'disk'
        for part in parts:
            name = f'{disk_name}-{part["name"]}'
            try:
                cow = self._cow_device(m, dev, part, name)
            except RuntimeError as e:
                m.skip(name, f'no read-only view: {e}')
                continue
            blkid = _run(['blkid', '-p', '-o', 'export', cow], check=False, run=self.run)
            info = parse_blkid(blkid)
            fstype = (info.get('TYPE') or '').lower()
            if fstype == 'lvm2_member' or fstype in _ENCRYPTED or fstype in _FS_OPTS:
                self._attach_volume(m, cow, name, part['size_bytes'], info)
            elif fstype:
                m.skip(name, f'unsupported filesystem {fstype!r}')
            elif whole and info.get('PTTYPE'):
                m.skip(name, f"a {info['PTTYPE']} partition table that could not be read ({size} bytes)")
            elif str(part.get('type') or '').lower() in _EMPTY_BY_DESIGN:
                log.info('partition %s: %s, no filesystem by design', name, _EMPTY_BY_DESIGN[str(part['type']).lower()])
            elif part['size_bytes'] < (8 << 20):
                log.info('partition %s: %d bytes, no filesystem (boot loader area)', name, part['size_bytes'])
            else:
                m.skip(name, 'no filesystem recognised' + ('' if blkid else ' (blkid returned nothing)'))

    def _attach_volume(self, m: Mount, dev: str, name: str, size_bytes: int, info: dict | None = None) -> None:
        """What a partition, logical volume or opened encrypted volume holds: a filesystem, an LVM
        physical volume, or an encrypted volume (which may hold either again)."""
        if info is None:
            info = parse_blkid(_run(['blkid', '-p', '-o', 'export', dev], check=False, run=self.run))
        fstype = (info.get('TYPE') or '').lower()
        if fstype == 'lvm2_member':
            self._attach_lvm(m, dev, name)
        elif fstype in _ENCRYPTED:
            self._unlock(m, dev, name, fstype, size_bytes)
        elif fstype in _FS_OPTS:
            self._mount_fs(m, dev, name, fstype, info.get('LABEL'), size_bytes)
        else:
            m.skip(name, f'unsupported filesystem {fstype!r}' if fstype else 'no filesystem recognised')

    def _unlock(self, m: Mount, dev: str, name: str, fstype: str, size_bytes: int) -> None:
        """Open an encrypted volume read-only with the first key that fits; a volume no key opens
        is listed in m.locked so the caller can ask for one."""
        ctype, kind = _ENCRYPTED[fstype]
        keys = list(m.keys)
        if m.stored_keys_vm and self.keystore is not None:
            ids = parse_bitlk_dump(_run(['cryptsetup', 'bitlkDump', dev], check=False, run=self.run, timeout=60))['key_ids'] \
                if ctype == 'bitlk' else []
            keys += [k for k in self.keystore.keys_for(key_ids=ids, vm=m.stored_keys_vm) if k not in keys]
        if not keys:
            m.locked.append(self._locked_entry(dev, name, kind, 'no stored key' if m.stored_keys_vm else 'key needed'))
            return
        dm = f'hcmflr-{m.id}-{name}-open'
        env = dict(os.environ, DM_DISABLE_UDEV='1')        # no udev in the container: cryptsetup must not wait for it
        # `dev` is the private copy-on-write view (or an LV on one), so writes never reach the backup.
        # LUKS opens writable: LVM inside it (Ubuntu's encrypted layout) must write its temporary VG
        # name. BitLocker holds NTFS, which mounts read-only, so it opens read-only.
        mode = ['--readonly'] if ctype == 'bitlk' else []
        opened = False
        for key in keys:
            try:
                r = self.run(['cryptsetup', 'open', *mode, '--type', ctype, dev, dm], input=key + '\n',
                             capture_output=True, text=True, timeout=120, env=env)
            except (OSError, subprocess.SubprocessError) as e:
                m.skip(name, f'{kind} volume could not be opened: {e}')
                return
            if getattr(r, 'returncode', 1) == 0:
                opened = True
                break
        if not opened:
            m.locked.append(self._locked_entry(dev, name, kind, 'no key matched'))
            return
        m.cleanup.append(['dmsetup', 'remove', '--noudevsync', '--retry', dm])     # = cryptsetup close, without udev
        minor = _run(['dmsetup', 'info', '-c', '--noheadings', '-o', 'minor', dm], run=self.run).strip()
        inner = f'/dev/dm-{minor}' if minor.isdigit() else f'/dev/mapper/{dm}'
        log.info('%s: %s volume opened read-only', name, kind)
        self._attach_volume(m, inner, name, size_bytes)

    def _locked_entry(self, dev: str, name: str, kind: str, reason: str) -> dict:
        """A locked volume as the window shows it; BitLocker adds the recovery key IDs so the admin can
        look up the key that was valid for this point (it changes when a key is rotated)."""
        entry = {'name': name, 'kind': kind, 'reason': reason}
        if kind == 'BitLocker':
            try:
                entry.update(parse_bitlk_dump(_run(['cryptsetup', 'bitlkDump', dev], check=False, run=self.run, timeout=60)))
            except (OSError, subprocess.SubprocessError, RuntimeError):
                pass
        return entry

    def _sector_size(self, dev: str) -> str:
        try:
            return _run(['blockdev', '--getss', dev], run=self.run) or '?'
        except RuntimeError:
            return '?'

    @classmethod
    def _sector(cls, dev: str, lba: int) -> bytes:
        return cls._read(dev, lba * SECTOR, SECTOR)

    @staticmethod
    def _read(dev: str, offset: int, length: int) -> bytes:
        try:
            with open(dev, 'rb') as fh:
                fh.seek(offset)
                return fh.read(length)
        except OSError:
            return b''

    def _cow_device(self, m: Mount, dev: str, part: dict, name: str) -> str:
        """read-only loop over the partition + dm snapshot with a sparse COW file -> writable, private view."""
        loop = _run(['losetup', '--find', '--show', '--read-only', '--offset', str(part['start_bytes']), '--sizelimit', str(part['size_bytes']), dev], run=self.run)
        m.cleanup.append(['losetup', '-d', loop])
        cow_file = os.path.join(m.root, f'{name}.cow')
        with open(cow_file, 'wb') as fh:
            fh.truncate(max(64 << 20, part['size_bytes'] // 50))     # 2 % of the partition, at least 64 MiB, sparse
        cow_loop = _run(['losetup', '--find', '--show', cow_file], run=self.run)
        m.cleanup.append(['losetup', '-d', cow_loop])
        dm = f'hcmflr-{m.id}-{name}'
        sectors = part['size_bytes'] // SECTOR
        # no udev in the container: no /dev/mapper/<name> symlink appears, so address the kernel node /dev/dm-<minor>
        _run(['dmsetup', 'create', dm, '--noudevsync', '--table', f'0 {sectors} snapshot {loop} {cow_loop} N 8'], run=self.run)
        m.cleanup.append(['dmsetup', 'remove', '--noudevsync', '--retry', dm])
        minor = _run(['dmsetup', 'info', '-c', '--noheadings', '-o', 'minor', dm], run=self.run).strip()
        return f'/dev/dm-{minor}' if minor.isdigit() else f'/dev/mapper/{dm}'

    def _mount_fs(self, m: Mount, dev: str, name: str, fstype: str, label: str | None, size_bytes: int) -> None:
        mtype, opts = _FS_OPTS[fstype]
        mp = os.path.join(m.root, name)
        os.makedirs(mp, exist_ok=True)
        try:
            try:
                _run(['mount', '-t', mtype, '-o', opts, dev, mp], run=self.run)
            except RuntimeError:
                if fstype != 'ntfs':
                    raise
                # kernel ntfs3 refused it: the userspace driver, which resolves /dev/dm-N to its
                # /dev/mapper name; without udev that node has to be made first
                if dev.startswith('/dev/dm-'):
                    try:
                        with open(f'/sys/block/{os.path.basename(dev)}/dm/name') as fh:
                            _run(['dmsetup', 'mknodes', fh.read().strip()], check=False, run=self.run)
                    except OSError:
                        pass
                _run(['mount', '-t', 'ntfs-3g', '-o', 'ro', dev, mp], run=self.run)
        except RuntimeError as e:
            # one filesystem that will not mount (say a damaged EFI partition) must not hide the others
            m.skip(name, f'{fstype} mount failed: {e}')
            return
        m.cleanup.append(['umount', mp])
        m.filesystems.append({'name': name, 'fstype': fstype, 'mountpoint': mp, 'label': label, 'size_bytes': size_bytes})

    def _attach_lvm(self, m: Mount, pv: str, name: str) -> None:
        vg = f'hcmflr{m.id}'[:30]
        # --devices restricts LVM to the COW copy: when the proxy backs up *itself* the same PV uuid is
        # live on its own root disk and LVM would otherwise ignore the copy as a duplicate
        dev = ['--devices', pv]
        try:
            _run(['vgimportclone', '--basevgname', vg] + dev + [pv], run=self.run)
            vg_name = _run(['pvs', '--noheadings', '-o', 'vg_name'] + dev + [pv], run=self.run).strip() or vg
            _run(['vgchange', '-ay'] + dev + [vg_name], run=self.run)
            m.cleanup.append(['vgchange', '-an'] + dev + [vg_name])
            # /dev/<vg>/<lv> and /dev/mapper/* are udev symlinks that never appear inside the container:
            # address logical volumes by their kernel device-mapper minor
            rows = [l.split() for l in _run(['lvs', '--noheadings', '--separator', ' ', '-o', 'lv_name,lv_kernel_minor'] + dev + [vg_name], run=self.run).splitlines() if l.strip()]
            lvs = [(r[0], f'/dev/dm-{r[1]}') for r in rows if len(r) == 2 and r[1].isdigit()]
        except RuntimeError as e:
            m.skip(name, f'LVM import failed: {e}')
            return
        if not lvs:
            m.skip(name, 'LVM physical volume without an active logical volume')
        for lv_label, lv in lvs:
            info = parse_blkid(_run(['blkid', '-p', '-o', 'export', lv], check=False, run=self.run))
            try:
                size = int(_run(['blockdev', '--getsize64', lv], run=self.run) or 0)
            except RuntimeError:
                size = 0
            self._attach_volume(m, lv, f'{name}-{lv_label}', size, info)

    # ---------------------------------------------------------------- browse
    def get(self, mid: str) -> Mount:
        m = self.mounts.get(mid)
        if not m:
            raise KeyError(mid)
        m.touch()
        return m

    @contextlib.contextmanager
    def streaming(self, mid: str):
        """Held for as long as a download reads from the mount: the idle sweep and an unmount leave a
        busy mount alone (last_used is only set when a download starts; a zip or ISO that streams longer
        than the idle limit was cut off without an error)."""
        with self._lock:                                # the lock unmount() checks the count under
            m = self.get(mid)
            m.streams += 1
        try:
            yield m
        finally:
            with self._lock:
                m.streams -= 1
            m.touch()

    def _resolve(self, m: Mount, path: str) -> tuple[dict | None, str]:
        """'/<fs name>/rest' -> (filesystem, absolute path inside its mount point); '/' -> (None, '')"""
        if m.inventory_only:
            raise InventoryOnly('this mount was opened for the vulnerability scan with stored keys: its files '
                                'cannot be listed or downloaded')
        parts = [p for p in (path or '/').split('/') if p and p not in ('.', '..')]
        if not parts:
            return None, ''
        fs = next((f for f in m.filesystems if f['name'] == parts[0]), None)
        if not fs:
            raise FileNotFoundError(path)
        return fs, _resolve_in_root(fs['mountpoint'], parts[1:])

    def ls(self, mid: str, path: str) -> dict:
        m = self.get(mid)
        fs, abs_path = self._resolve(m, path)
        if fs is None:
            return {'path': '/', 'entries': [{'name': f['name'], 'kind': 'dir', 'size': f['size_bytes'], 'fstype': f['fstype'], 'label': f.get('label')} for f in m.filesystems]}
        entries = []
        with os.scandir(abs_path) as it:
            for e in it:
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                kind = 'dir' if stat.S_ISDIR(st.st_mode) else 'link' if stat.S_ISLNK(st.st_mode) else 'file' if stat.S_ISREG(st.st_mode) else 'other'
                entries.append({'name': e.name, 'kind': kind, 'size': st.st_size if kind == 'file' else None, 'mtime': int(st.st_mtime)})
        entries.sort(key=lambda x: (x['kind'] != 'dir', x['name'].lower()))
        return {'path': '/' + '/'.join(p for p in path.split('/') if p), 'entries': entries}

    def open_file(self, mid: str, path: str):
        """(file object, size, basename) for streaming a regular file."""
        m = self.get(mid)
        fs, abs_path = self._resolve(m, path)
        if fs is None or not os.path.isfile(abs_path):
            raise FileNotFoundError(path)
        return open(abs_path, 'rb'), os.path.getsize(abs_path), os.path.basename(abs_path)

    def iter_zip(self, mid: str, paths: list[str], chunk: int = 1 << 20):
        """Stream a zip of files and directories (recursively), without materialising it."""
        with self.streaming(mid) as m:
            buf = _StreamBuffer()
            zf = zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED, allowZip64=True)
            for p in paths:
                fs, abs_path = self._resolve(m, p)
                if fs is None:
                    continue
                arc_root = '/'.join(x for x in p.split('/') if x)
                if os.path.isdir(abs_path):
                    for dirpath, _, files in os.walk(abs_path):
                        for f in files:
                            full = os.path.join(dirpath, f)
                            # links are left out of a zip: os.path.isfile would follow one out of the backup
                            if not os.path.islink(full) and os.path.isfile(full):
                                yield from self._zip_entry(zf, buf, full, os.path.join(arc_root, os.path.relpath(full, abs_path)), chunk)
                elif os.path.isfile(abs_path):
                    yield from self._zip_entry(zf, buf, abs_path, arc_root, chunk)
            zf.close()
            yield from buf.drain()

    @staticmethod
    def _zip_entry(zf: zipfile.ZipFile, buf: '_StreamBuffer', path: str, arcname: str, chunk: int):
        """One file into the zip in `chunk` pieces, drained after each: zf.write() hands back only after the
        whole file, so its compressed form sat in memory (a 20 GiB file OOM-killed the proxy). The entry's
        size comes from stat (the point is mounted read-only), so zipfile picks zip64 where it is needed."""
        zinfo = zipfile.ZipInfo.from_file(path, arcname)
        zinfo.compress_type = zf.compression
        with open(path, 'rb') as src, zf.open(zinfo, 'w') as dest:
            while True:
                b = src.read(chunk)
                if not b:
                    break
                dest.write(b)
                yield from buf.drain()
        yield from buf.drain()

    # ------------------------------------------------------------------- ISO
    def iso_command(self, mid: str, paths: list[str], print_size: bool = False) -> list[str]:
        """genisoimage with graft points so the selection keeps its directory names (Rock Ridge + Joliet)."""
        m = self.get(mid)
        grafts = []
        for p in paths:
            fs, abs_path = self._resolve(m, p)
            if fs is None or not os.path.exists(abs_path):
                continue
            arc = '/'.join(x for x in p.split('/') if x)
            grafts.append(f'{arc}={abs_path}')
        if not grafts:
            raise FileNotFoundError('nothing to pack')
        cmd = ['genisoimage', '-quiet', '-R', '-J', '-joliet-long', '-iso-level', '3', '-V', 'HCM_RECOVERY', '-graft-points']
        cmd += ['-print-size'] if print_size else ['-o', '-']
        return cmd + grafts

    def iso_size(self, mid: str, paths: list[str]) -> int:
        """Exact size in bytes of the ISO that iter_iso() will stream (needed before a HyperCore upload)."""
        out = _run(self.iso_command(mid, paths, print_size=True), run=self.run, timeout=3600)
        nums = re.findall(r'\d+', out.strip().splitlines()[-1] if out.strip() else '')
        if not nums:
            raise RuntimeError(f'could not determine ISO size: {out[:200]}')
        return int(nums[-1]) * 2048          # genisoimage prints the size in 2048-byte extents

    def iter_iso(self, mid: str, paths: list[str], chunk: int = 1 << 20, popen=subprocess.Popen):
        with self.streaming(mid):
            proc = popen(self.iso_command(mid, paths), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                while True:
                    b = proc.stdout.read(chunk)
                    if not b:
                        break
                    yield b
            finally:
                proc.stdout.close()
                rc = proc.wait(timeout=60)
                if rc:
                    log.warning('genisoimage exited with %s: %s', rc, (proc.stderr.read() or b'')[:300])

    # --------------------------------------------------------------- unmount
    def unmount(self, mid: str, force: bool = False) -> None:
        """Raises MountBusy while a download reads from the mount (unless force: the proxy stops)."""
        with self._lock:
            m = self.mounts.get(mid)
            if m and m.streams and not force:
                m.unmount_requested = True
                raise MountBusy(f'a download from mount {mid} is still running; it is unmounted when that ends')
            self.mounts.pop(mid, None)
        if m:
            self._teardown(m)

    def _teardown(self, m: Mount) -> None:
        for cmd in reversed(m.cleanup):
            try:
                if cmd[0] == '__release_target__':
                    self.mounter.release(cmd[1])
                else:
                    _run(cmd, check=False, run=self.run, timeout=120)
            except Exception:                           # noqa: BLE001
                log.warning('cleanup step failed: %s', cmd, exc_info=True)
        try:
            m.stack.close()
        except Exception:                               # noqa: BLE001
            log.warning('nbd detach failed for mount %s', m.id, exc_info=True)
        shutil.rmtree(m.root, ignore_errors=True)

    def sweep_idle(self) -> int:
        now = time.time()
        idle = [mid for mid, m in list(self.mounts.items())
                if not m.streams and (m.unmount_requested or now - m.last_used > self.idle_seconds)]
        n = 0
        for mid in idle:
            log.info('unmounting idle point mount %s', mid)
            try:
                self.unmount(mid)
                n += 1
            except MountBusy:                           # a download started meanwhile
                pass
        return n

    def unmount_all(self) -> None:
        for mid in list(self.mounts):
            self.unmount(mid, force=True)

    def cleanup_leftovers(self) -> dict:
        """Undo what a previous container life left behind when it was stopped while a point was
        mounted: filesystems mounted under our directory, hcmflr volume groups, hcmflr-* snapshot
        devices and the loop devices under them. Best effort, in teardown order."""
        n = {'mounts': 0, 'vgs': 0, 'dm': 0, 'loops': 0}
        try:
            with open('/proc/mounts') as fh:
                mps = [ln.split()[1] for ln in fh if len(ln.split()) > 1 and ln.split()[1].startswith(self.base + '/')]
        except OSError:
            mps = []
        for mp in sorted(mps, key=len, reverse=True):
            _run(['umount', mp], check=False, run=self.run); n['mounts'] += 1
        for vg in _run(['vgs', '--noheadings', '-o', 'vg_name'], check=False, run=self.run).split():
            if vg.startswith('hcmflr'):
                _run(['vgchange', '-an', vg], check=False, run=self.run); n['vgs'] += 1
        names = [ln.split()[0] for ln in _run(['dmsetup', 'ls'], check=False, run=self.run).splitlines() if ln.split()]
        # opened encrypted volumes (-open) sit on top of the snapshots: remove them first
        for name in sorted((x for x in names if x.startswith('hcmflr-')), key=lambda x: not x.endswith('-open')):
            _run(['dmsetup', 'remove', '--noudevsync', '--retry', name], check=False, run=self.run); n['dm'] += 1
        for line in _run(['losetup', '-a'], check=False, run=self.run).splitlines():
            dev = line.split(':')[0]
            if dev.startswith('/dev/loop') and (self.base in line or '(/dev/nbd' in line):
                _run(['losetup', '-d', dev], check=False, run=self.run); n['loops'] += 1
        for d in os.listdir(self.base) if os.path.isdir(self.base) else []:
            shutil.rmtree(os.path.join(self.base, d), ignore_errors=True)
        return n


class _StreamBuffer(io.RawIOBase):
    """A write sink for ZipFile whose content is drained in chunks by a generator."""

    def __init__(self):
        self._chunks: list[bytes] = []
        self._pos = 0

    def writable(self):
        return True

    def write(self, b):
        data = bytes(b)
        self._chunks.append(data)
        self._pos += len(data)
        return len(data)

    def tell(self):
        return self._pos

    def seekable(self):
        return False

    def drain(self):
        chunks, self._chunks = self._chunks, []
        for c in chunks:
            yield c
