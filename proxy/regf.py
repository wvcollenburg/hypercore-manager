"""
regf.py — a small, read-only reader for Windows registry hive files (the "regf" format).

Only what the vulnerability scan needs: open a key by path, list its subkeys, read its values. Written
because the general-purpose parsers are either slow on the thousands of keys a SOFTWARE or SYSTEM hive has
(regipy: ~14 ms per subkey) or unmaintained. It also replays a hive's transaction logs (see replay()).

The hive comes from a guest and is untrusted: every offset is bounds-checked, subkey-list recursion is
limited, and anything malformed raises RegfError for that key, never more.

Layout (all little-endian): a 4096-byte base block ('regf', root cell offset at 0x24), then hive bins
whose cells are addressed by offset from byte 4096. A cell starts with an int32 size (negative = in use).
  nk  key:   counts and offsets of its subkey list and value list, its name at 0x4C
  lf/lh/li/ri  subkey lists (ri points at further lists)
  vk  value: name, type, data size (high bit set = data inline), data offset; data over 16344 bytes in
             a 'db' big-data cell made of segments
"""
from __future__ import annotations

import mmap
import os
import shutil
import struct

BASE = 4096
_MAX_DEPTH = 8                      # ri -> lf nesting; real hives use one level
_BIG_DATA_SEGMENT = 16344

REG_SZ, REG_EXPAND_SZ, REG_BINARY, REG_DWORD, REG_DWORD_BE, REG_MULTI_SZ, REG_QWORD = 1, 2, 3, 4, 5, 7, 11


class RegfError(ValueError):
    pass


class Hive:
    def __init__(self, data: bytes):
        if len(data) < BASE or data[:4] != b'regf':
            raise RegfError('not a registry hive (no regf signature)')
        self.data = data
        self.minor = struct.unpack_from('<I', data, 0x18)[0]
        self.root = struct.unpack_from('<I', data, 0x24)[0]
        self.skipped: list[str] = []                                   # damaged subkeys passed over, for a note

    @classmethod
    def open(cls, path: str) -> 'Hive':
        """Mapped, not read: a 300 MiB SOFTWARE hive costs page cache the kernel can drop, not process memory."""
        with open(path, 'rb') as fh:
            if os.fstat(fh.fileno()).st_size < BASE:
                raise RegfError('not a registry hive (too short)')
            return cls(mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ))

    # --------------------------------------------------------------------- cells
    def _cell(self, off: int) -> tuple[int, int]:
        """(start of the cell's data, its length) for a cell offset."""
        pos = BASE + off
        if off < 0 or pos + 4 > len(self.data):
            raise RegfError(f'cell offset {off:#x} outside the hive')
        size = struct.unpack_from('<i', self.data, pos)[0]
        size = -size if size < 0 else size
        if size < 8 or pos + size > len(self.data):
            raise RegfError(f'bad cell size at {off:#x}')
        return pos + 4, size - 4

    def _u(self, fmt: str, start: int, length: int, at: int):
        if at + struct.calcsize(fmt) > length:
            raise RegfError('cell too short')
        return struct.unpack_from(fmt, self.data, start + at)

    # --------------------------------------------------------------------- keys
    def _nk(self, off: int) -> dict:
        s, n = self._cell(off)
        if self.data[s:s + 2] != b'nk':
            raise RegfError(f'expected a key at {off:#x}')
        flags, = self._u('<H', s, n, 2)
        nsub, = self._u('<I', s, n, 0x14)
        sublist, = self._u('<I', s, n, 0x1C)
        nval, = self._u('<I', s, n, 0x24)
        vallist, = self._u('<I', s, n, 0x28)
        nlen, = self._u('<H', s, n, 0x48)
        if 0x4C + nlen > n:
            raise RegfError('key name outside its cell')
        raw = self.data[s + 0x4C:s + 0x4C + nlen]
        name = raw.decode('latin-1') if flags & 0x20 else raw.decode('utf-16-le', 'replace')
        return {'off': off, 'name': name, 'nsub': nsub, 'sublist': sublist, 'nval': nval, 'vallist': vallist}

    def _subkey_offsets(self, off: int, depth: int = 0, seen: set | None = None) -> list[int]:
        seen = set() if seen is None else seen
        if depth > _MAX_DEPTH:
            raise RegfError('subkey lists nested too deep')
        if off in seen:                                               # a list that points back at itself
            raise RegfError(f'subkey list loop at {off:#x}')
        seen.add(off)
        s, n = self._cell(off)
        sig = self.data[s:s + 2]
        count, = self._u('<H', s, n, 2)
        if sig in (b'lf', b'lh'):
            return [self._u('<I', s, n, 4 + 8 * i)[0] for i in range(count)]
        if sig == b'li':
            return [self._u('<I', s, n, 4 + 4 * i)[0] for i in range(count)]
        if sig == b'ri':
            out = []
            for i in range(count):
                out += self._subkey_offsets(self._u('<I', s, n, 4 + 4 * i)[0], depth + 1, seen)
            return out
        raise RegfError(f'unknown subkey list {sig!r}')

    def _children(self, nk: dict) -> list[dict]:
        if not nk['nsub'] or nk['sublist'] == 0xFFFFFFFF:
            return []
        out = []
        for o in self._subkey_offsets(nk['sublist']):
            try:
                out.append(self._nk(o))
            except RegfError as e:                                     # one damaged subkey, not its siblings
                self.skipped.append(f"{nk['name']}: {e}")
        return out

    def _find(self, path: str) -> dict | None:
        nk = self._nk(self.root)
        for part in [p for p in path.split('\\') if p]:            # '/' is a legal character in a key name
            want = part.lower()
            nk = next((c for c in self._children(nk) if c['name'].lower() == want), None)
            if nk is None:
                return None
        return nk

    # --------------------------------------------------------------------- values
    def _data(self, off: int, size: int) -> bytes:
        s, n = self._cell(off)
        if size <= n:
            return self.data[s:s + size]
        if self.minor >= 4 and self.data[s:s + 2] == b'db':          # big data: segments of up to 16344 bytes
            count, = self._u('<H', s, n, 2)
            seglist, = self._u('<I', s, n, 4)
            ls, ln = self._cell(seglist)
            out = b''
            for i in range(count):
                o, = self._u('<I', ls, ln, 4 * i)
                ss, sn = self._cell(o)
                out += self.data[ss:ss + min(sn, _BIG_DATA_SEGMENT)]
            return out[:size]
        raise RegfError('value data outside its cell')

    def _vk(self, off: int):
        s, n = self._cell(off)
        if self.data[s:s + 2] != b'vk':
            raise RegfError(f'expected a value at {off:#x}')
        nlen, = self._u('<H', s, n, 2)
        dsize, = self._u('<I', s, n, 4)
        doff, = self._u('<I', s, n, 8)
        vtype, = self._u('<I', s, n, 12)
        flags, = self._u('<H', s, n, 16)
        if 0x14 + nlen > n:
            raise RegfError('value name outside its cell')
        raw = self.data[s + 0x14:s + 0x14 + nlen]
        name = raw.decode('latin-1') if flags & 1 else raw.decode('utf-16-le', 'replace')
        if dsize & 0x80000000:                                         # inline: the data is in the offset field
            data = struct.pack('<I', doff)[:dsize & 0x7FFFFFFF]
        elif dsize == 0:
            data = b''
        else:
            data = self._data(doff, dsize)
        return name or '(default)', vtype, data

    @staticmethod
    def decode(vtype: int, data: bytes):
        if vtype in (REG_SZ, REG_EXPAND_SZ):
            return data.decode('utf-16-le', 'replace').split('\x00', 1)[0]
        if vtype == REG_MULTI_SZ:
            return [x for x in data.decode('utf-16-le', 'replace').split('\x00') if x]
        if vtype == REG_DWORD and len(data) >= 4:
            return struct.unpack_from('<I', data)[0]
        if vtype == REG_DWORD_BE and len(data) >= 4:
            return struct.unpack_from('>I', data)[0]
        if vtype == REG_QWORD and len(data) >= 8:
            return struct.unpack_from('<Q', data)[0]
        return data.hex()

    def _values(self, nk: dict) -> dict:
        if not nk['nval'] or nk['vallist'] == 0xFFFFFFFF:
            return {}
        s, n = self._cell(nk['vallist'])
        out = {}
        for i in range(nk['nval']):
            off, = self._u('<I', s, n, 4 * i)
            try:
                name, vtype, data = self._vk(off)
            except RegfError:
                continue                                               # one damaged value, not the whole key
            out[name] = self.decode(vtype, data)
        return out

    # --------------------------------------------------------------------- the two calls the scan needs
    def values(self, path: str) -> dict | None:
        nk = self._find(path)
        return None if nk is None else self._values(nk)

    def subkeys(self, path: str) -> list[tuple[str, dict]]:
        nk = self._find(path)
        if nk is None:
            return []
        out = []
        for c in self._children(nk):
            try:
                out.append((c['name'], self._values(c)))
            except RegfError:
                out.append((c['name'], {}))
        return out


# ------------------------------------------------------------------------------- transaction log replay
# Windows writes registry changes to <hive>.LOG1 / .LOG2 first and reconciles them into the hive file
# later (up to an hour), so a hive read from a snapshot of a running machine is often "dirty": the
# newest state is only in the logs. New-format logs (Windows 8.1 / Server 2012 R2 and later): a 512-byte
# copy of the base block, then HvLE entries from 0x200, each holding whole dirty pages and two Marvin32
# hashes. Entries are applied only in unbroken sequence from where the hive stopped, and replay stops at
# the first entry that is torn, out of sequence or out of bounds -- what Windows itself does at boot.
_MARVIN_SEED = 0x82EF4D887A4E55C5
_M32 = 0xFFFFFFFF
LOG_MAX = 512 << 20                        # a log is a few MiB; larger is not a log worth trusting


def marvin32(data: bytes, seed: int = _MARVIN_SEED) -> int:
    lo, hi = seed & _M32, seed >> 32
    n = len(data) & ~3
    for (w,) in struct.iter_unpack('<I', data[:n]):
        lo = (lo + w) & _M32
        hi ^= lo; lo = ((lo << 20) | (lo >> 12)) & _M32
        lo = (lo + hi) & _M32; hi = ((hi << 9) | (hi >> 23)) & _M32
        hi ^= lo; lo = ((lo << 27) | (lo >> 5)) & _M32
        lo = (lo + hi) & _M32; hi = ((hi << 19) | (hi >> 13)) & _M32
    r = data[n:]
    lo = (lo + (0x80, 0x8000 | r[0] if r else 0, 0x800000 | int.from_bytes(r[:2], 'little'),
                0x80000000 | int.from_bytes(r[:3], 'little'))[len(r)]) & _M32
    for _ in range(2):
        hi ^= lo; lo = ((lo << 20) | (lo >> 12)) & _M32
        lo = (lo + hi) & _M32; hi = ((hi << 9) | (hi >> 23)) & _M32
        hi ^= lo; lo = ((lo << 27) | (lo >> 5)) & _M32
        lo = (lo + hi) & _M32; hi = ((hi << 19) | (hi >> 13)) & _M32
    return (hi << 32) | lo


def base_checksum(block: bytes) -> int:
    c = 0
    for (w,) in struct.iter_unpack('<I', block[:508]):
        c ^= w
    return 0xFFFFFFFE if c == 0xFFFFFFFF else 1 if c == 0 else c


def _base_ok(block: bytes) -> bool:
    return len(block) >= 512 and block[:4] == b'regf' and base_checksum(block) == struct.unpack_from('<I', block, 508)[0]


def _read_entry(fh, off: int, size: int, verify: bool = True):
    """(entry size, sequence, flags, hive bins size, [(offset, page)]) of the HvLE entry at `off`, or None
    when there is none or it is unsound (torn write, bad hash, out of bounds)."""
    if off + 40 > size:
        return None
    fh.seek(off)
    head = fh.read(40)
    if head[:4] != b'HvLE':
        return None
    esize, flags, seq, hbins, count = struct.unpack_from('<IIIII', head, 4)
    if esize < 40 or esize % 512 or off + esize > size or not hbins or hbins % 4096 or 40 + 8 * count > esize:
        return None
    fh.seek(off)
    entry = fh.read(esize)
    if verify:
        h1, h2 = struct.unpack_from('<QQ', entry, 0x18)
        if marvin32(entry[0x28:]) != h1 or marvin32(entry[:0x20]) != h2:
            return None
    pages, at = [], 40 + 8 * count
    for i in range(count):
        poff, psize = struct.unpack_from('<II', entry, 40 + 8 * i)
        if at + psize > esize or poff + psize > hbins:
            return None
        pages.append((poff, entry[at:at + psize]))
        at += psize
    return esize, seq, flags, hbins, pages


def _log_entries(fh, size: int):
    """(offset, sequence) of each sound entry in file order, up to the first that is not."""
    off = 512
    while (e := _read_entry(fh, off, size)) is not None:
        yield off, e[1]
        off += e[0]


def replay(path: str, logs: list[str], out: str) -> tuple[str, int, str | None]:
    """(file to read, entries applied, note) for a hive and its logs. A clean hive is read in place; a
    dirty one is copied to `out` and the log entries that continue it are applied there."""
    with open(path, 'rb') as fh:
        base = fh.read(BASE)
    if len(base) < BASE or base[:4] != b'regf':
        raise RegfError('not a registry hive (no regf signature)')
    valid = _base_ok(base)
    seq1, seq2 = struct.unpack_from('<II', base, 4)
    if valid and seq1 == seq2:
        return path, 0, None                                          # clean: later log entries are ignored
    found, old = [], False
    for p in logs:
        size = os.path.getsize(p)
        if size < 1024 or size > LOG_MAX:
            continue
        with open(p, 'rb') as fh:
            head = fh.read(516)
        if not _base_ok(head):
            continue
        if struct.unpack_from('<I', head, 0x1C)[0] != 6:
            old = old or head[512:516] == b'DIRT'
            continue
        found.append((struct.unpack_from('<I', head, 4)[0], p, head[:512]))
    found.sort()
    if not valid:                                                     # base block lost: only the newest log
        found = found[-1:]
    plan, expected = [], None                                         # [(log, entry offset)] in apply order
    for log_seq, p, head in found:
        took = False
        with open(p, 'rb') as fh:
            for i, (off, seq) in enumerate(_log_entries(fh, os.path.getsize(p))):
                if expected is None:
                    if i or seq != log_seq or (valid and seq < seq2):
                        break                                         # a stale log: try the next one
                    first_head = head
                elif seq != expected:
                    break
                plan.append((p, off))
                expected, took = seq + 1, True
        if expected is not None and not took:
            break                                                     # this log does not continue the chain
    if not plan:
        why = 'old-format transaction logs (Windows 8 / Server 2012 and older) are not applied' if old else \
            'no transaction log continues it'
        return path, 0, f'hive not cleanly closed and {why}; read as last written'
    shutil.copyfile(path, out)
    last = None
    with open(out, 'r+b') as dst:
        if not valid:
            dst.write(first_head)
        for p, off in plan:
            with open(p, 'rb') as fh:
                _, seq, flags, hbins, pages = _read_entry(fh, off, os.path.getsize(p), verify=False)
            if BASE + hbins > os.fstat(dst.fileno()).st_size:
                dst.truncate(BASE + hbins)                            # the hive grew after it was last written
            for poff, page in pages:
                dst.seek(BASE + poff)
                dst.write(page)
            last = (seq, flags, hbins)
        dst.seek(0)
        hdr = bytearray(dst.read(512))
        struct.pack_into('<II', hdr, 4, last[0], last[0])
        struct.pack_into('<I', hdr, 0x28, last[2])
        struct.pack_into('<I', hdr, 0x90, (struct.unpack_from('<I', hdr, 0x90)[0] & ~1) | (last[1] & 1))
        struct.pack_into('<I', hdr, 508, base_checksum(hdr))
        dst.seek(0)
        dst.write(hdr)
    return out, len(plan), None
