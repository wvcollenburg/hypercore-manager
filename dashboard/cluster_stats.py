"""
cluster_stats.py — per cluster, the two figures the overview's cards show: running VMs and storage use.

Both come from what the collector already wrote to InfluxDB (no HyperCore call), for many clusters in two
queries. Storage is what the Infraviewer's storage chart shows: the used bytes of every physical drive over their
capacity. A VM counts as running when the state of its newest inventory sample is RUNNING; the state is a tag, so a
VM that was started or stopped inside the window has a series per state and only its newest one counts.
Everything in here is pure so it is unit-tested without InfluxDB.
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Iterable

WINDOW_MINUTES = 15      # newer than this, or the cluster has no figures (the collector writes every minute)


def _flux_set(values) -> str:
    return '[' + ', '.join(json.dumps(v) for v in values) + ']'


def flux_queries(bucket: str, cluster_ids: list[str]) -> tuple[str, str]:
    """(drives, vms): the newest sample per drive (used and capacity) and per VM inventory series."""
    only = f'|> filter(fn: (r) => contains(value: r["cluster_id"], set: {_flux_set(cluster_ids)}))'
    drives = f'''
    from(bucket: "{bucket}")
      |> range(start: -{WINDOW_MINUTES}m)
      |> filter(fn: (r) => r["_measurement"] == "drive_metrics")
      |> filter(fn: (r) => r["_field"] == "used_bytes" or r["_field"] == "capacity_bytes")
      {only}
      |> last()
    '''
    vms = f'''
    from(bucket: "{bucket}")
      |> range(start: -{WINDOW_MINUTES}m)
      |> filter(fn: (r) => r["_measurement"] == "vm_inventory" and r["_field"] == "num_vcpu")
      {only}
      |> last()
    '''
    return drives, vms


def build(drive_rows: Iterable[tuple], vm_rows: Iterable[tuple]) -> dict[str, dict]:
    """
    drive_rows — (cluster_id, drive_uuid, field, time, value): the newest used_bytes / capacity_bytes per drive series
    vm_rows    — (cluster_id, vm_uuid, vm_state, time): the newest sample of each VM inventory series
    Returns {cluster_id: {vms_running, vms_total, storage_used_bytes, storage_capacity_bytes}}; a cluster without
    drive samples has no storage figures (None), one without VM samples no VM figures.
    """
    out: dict[str, dict] = {}

    def entry(cid):
        return out.setdefault(cid, {'vms_running': None, 'vms_total': None,
                                    'storage_used_bytes': None, 'storage_capacity_bytes': None})

    # a drive's newest value per field: a drive whose tags changed (moved slot) has two series, one counts
    per_drive: dict[tuple[str, str, str], tuple[datetime, float]] = {}
    for cid, drive, field, when, value in drive_rows:
        k = (cid, drive, field)
        if value is not None and (k not in per_drive or when >= per_drive[k][0]):
            per_drive[k] = (when, value)
    for (cid, _drive, field), (_when, value) in per_drive.items():
        e = entry(cid)
        key = 'storage_used_bytes' if field == 'used_bytes' else 'storage_capacity_bytes'
        e[key] = (e[key] or 0) + int(value)

    newest: dict[tuple[str, str], tuple[datetime, str]] = {}
    for cid, vm, state, when in vm_rows:
        k = (cid, vm)
        if k not in newest or when >= newest[k][0]:
            newest[k] = (when, state)
    for (cid, _vm), (_when, state) in newest.items():
        e = entry(cid)
        e['vms_total'] = (e['vms_total'] or 0) + 1
        e['vms_running'] = (e['vms_running'] or 0) + (1 if state == 'RUNNING' else 0)
    return out
