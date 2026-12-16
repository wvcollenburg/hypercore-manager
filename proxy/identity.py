"""
identity.py — who is this proxy? Used by the backup service to find the proxy's own VM on the
cluster (MAC addresses match VirDomain.netDevs) and to learn what the proxy can do.
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess

VERSION = '0.8.0'
_SKIP_PREFIXES = ('lo', 'docker', 'veth', 'br-', 'virbr', 'cni', 'flannel', 'tun', 'tap', 'wg')


def _host_network() -> bool:
    try:
        import netcheck
        return netcheck.host_network()
    except Exception:                                   # noqa: BLE001
        return False


def host_macs(host_net_dir: str) -> list[dict]:
    """[{ifname, mac}] for physical-looking interfaces found under a bind-mounted /sys/class/net."""
    out = []
    try:
        names = sorted(os.listdir(host_net_dir))
    except OSError:
        return out
    for n in names:
        if n.startswith(_SKIP_PREFIXES):
            continue
        try:
            with open(os.path.join(host_net_dir, n, 'address')) as fh:
                mac = fh.read().strip().upper()
        except OSError:
            continue
        if mac and mac != '00:00:00:00:00:00':
            out.append({'ifname': n, 'mac': mac})
    return out


def _tool_version(cmd: list[str]) -> str | None:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return (r.stdout or r.stderr).strip().splitlines()[0] if (r.stdout or r.stderr) else None
    except (OSError, subprocess.SubprocessError, IndexError):
        return None


SELFCHECK: dict = {}        # result of the start-up self-check (images.NbdBackend.selfcheck)


def identity(cfg, backend_name: str, nbd_free: int | None) -> dict:
    return {
        'service': 'hcm-proxy',
        'version': VERSION,
        'hostname': socket.gethostname(),
        'macs': host_macs(cfg.host_net),
        'backend': backend_name,
        'options': {'lazy_refcounts': cfg.qcow2_lazy_refcounts, 'nbd_cache': cfg.nbd_cache, 'writers': cfg.writers},
        'capabilities': {
            'nbd_slots_free': nbd_free,
            # the write-only key store (stored BitLocker / LUKS keys for the scan); off on the stack's own proxy
            'keystore': bool(getattr(cfg, 'keystore', False)),
            'qemu_img': _tool_version(['qemu-img', '--version']),
            'mount_cifs': shutil.which('mount.cifs') is not None,
            'mount_nfs': shutil.which('mount.nfs') is not None or shutil.which('mount.nfs4') is not None,
            'jobs': ['backup', 'flatten', 'synthesize', 'verify', 'sweep', 'prune', 'delete_chain', 'stage', 'bench', 'netcheck'],
            # network tests of test restores need the VM's own NICs: true when the container runs with --network host
            'host_network': _host_network(),
            # a resized disk arrives with `full: true` and is written without a backing file
            'full_flag': True,
            # verify accepts upto_seq and reports progress (points, bytes)
            'verify_upto': True,
            # stage writes through qemu-img convert, not an nbd attach
            'stage_convert': True,
            'selfcheck': SELFCHECK.get('ok'),
            'mounts': True,
            # accepts a pushed image tarball on POST /update; the host swaps the container (needs PROXY_UPDATE_DIR)
            'update': bool(cfg.update_dir and os.path.isdir(cfg.update_dir)),
            # GET /support/bundle: log, jobs, mounts and system state as one zip
            'support_bundle': True,
            'filesystems': ['ext4', 'ext3', 'ext2', 'xfs', 'btrfs', 'vfat', 'ntfs', 'exfat', 'lvm'],
            # POST /mounts takes keys: BitLocker and LUKS volumes are opened read-only with them
            'unlock': ['bitlocker', 'luks'],
        },
    }
