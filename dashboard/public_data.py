"""
public_data.py — the newest values the public API reports, from what the collector wrote (plans/SPEC-public-api-v1.md).

Only current values, never histories (backlog #9): one `last()` query per measurement for all the clients'
clusters, over the last WINDOW. The builders are pure so they are unit-tested on synthetic records:
a record is (time, values) where values carries the tags plus `_field` and `_value`, like the Flux client's.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Iterable

WINDOW = '15m'
STALE_SECONDS = 300            # data older than this: the cluster counts as not reachable


def _set(values) -> str:
    return '[' + ', '.join(json.dumps(v) for v in values) + ']'


_TAG_VALUE = re.compile(r'^[A-Za-z0-9-]+$')


def flux_in(tag: str, values) -> str:
    """A Flux predicate "tag is one of values" that InfluxDB can push down to its storage engine.

    A regex on a tag is pushed down; contains() is not, and a filter InfluxDB cannot push down makes every step
    after it (other filters, last()) run in the query engine over the raw points: all fields of the measurement,
    or with the filter first all measurements, of every listed cluster (measured: 1.13.0's /metrics took 51 s
    on an MSP installation, InfluxDB at 145 % CPU). Values that are not plain ids (never so for cluster and VM
    uuids) fall back to contains()."""
    vals = list(dict.fromkeys(str(v) for v in values))
    if not vals:
        return 'false'
    if all(_TAG_VALUE.match(v) for v in vals):
        return f'r[{json.dumps(tag)}] =~ /^({"|".join(vals)})$/'
    return f'contains(value: r[{json.dumps(tag)}], set: {_set(vals)})'


def flux_latest(bucket: str, measurement: str, fields: Iterable[str], cluster_ids: list[str],
                vm_uuid: str | None = None) -> str:
    """The newest point of each series of `measurement` for these fields and clusters. One filter that InfluxDB
    pushes down whole, last() included (see flux_in)."""
    fl = ' or '.join(f'r["_field"] == {json.dumps(f)}' for f in fields)
    vm = f' and r["vm_uuid"] == {json.dumps(vm_uuid)}' if vm_uuid else ''
    return f'''
    from(bucket: "{bucket}")
      |> range(start: -{WINDOW})
      |> filter(fn: (r) => r["_measurement"] == {json.dumps(measurement)} and ({fl}) and {flux_in('cluster_id', cluster_ids)}{vm})
      |> last()
    '''


def newest(records: Iterable[tuple[datetime, dict]], key) -> dict:
    """{key(values): {'_time': newest time, 'tags': values of the newest point, field: value}}. A series whose tags
    changed (a VM that moved node or changed state) has several series: per field the newest point wins, and the
    tags are those of the newest point of all."""
    out: dict = {}
    times: dict = {}
    for when, values in records:
        k = key(values)
        if k is None:
            continue
        row = out.setdefault(k, {'_time': None, 'tags': {}})
        f = values.get('_field')
        if (k, f) in times and times[(k, f)] > when:
            continue
        times[(k, f)] = when
        row[f] = values.get('_value')
        if row['_time'] is None or when >= row['_time']:
            row['_time'] = when
            row['tags'] = {t: v for t, v in values.items() if not t.startswith('_') and t not in ('result', 'table')}
    return out


def _num(v, cast=float):
    try:
        return cast(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _ratio(pct):
    v = _num(pct)
    return round(v / 100.0, 4) if v is not None else None


def nodes(node_records, registry_rows: list[dict]) -> dict[str, list[dict]]:
    """Per cluster its nodes: the registry rows (config.cluster_nodes, present ones) joined with the newest node_metrics."""
    latest = newest(node_records, lambda v: (v.get('cluster_id'), v.get('node_uuid')))
    out: dict[str, list[dict]] = {}
    for r in registry_rows:
        if not r.get('present', True):
            continue
        cid, uuid = str(r['cluster_id']), r['node_uuid']
        m = latest.get((cid, uuid), {})
        witness = r.get('supports_virtualization') is False
        allow = r.get('allow_running_vms')
        virt = r.get('virtualization_online')
        out.setdefault(cid, []).append({
            'node_uuid': uuid, 'peer_id': r.get('peer_id'), 'lan_ip': r.get('lan_ip'),
            'online': (r.get('network_status') or '').upper() == 'ONLINE',
            'in_cluster': (r.get('disposition') or '').upper() == 'IN',
            'maintenance': bool(not witness and virt and allow is False),
            'witness': witness,
            'allow_running_vms': allow,
            'cpu_ratio': _ratio(m.get('cpu_usage')),
            'cpu_threads': _num(m.get('num_threads'), int),
            'memory_bytes_total': _num(m.get('mem_size'), int),
            'memory_bytes_used': _num(m.get('total_mem_usage_bytes'), int),
            'vms_running': 0,
            '_time': m.get('_time'),
        })
    for lst in out.values():
        lst.sort(key=lambda n: (n['peer_id'] is None, n['peer_id'] or 0, n['node_uuid']))
    return out


def vms(inventory_records, cpu_records, vsd_records, disk_records, index: dict[str, list[dict]]) -> list[dict]:
    """One row per VM from the newest inventory sample, joined with its newest CPU, its disks' newest IOPS and
    sizes, and the console service's VM index (tags, description, NICs, IPs) per cluster."""
    inv = newest(inventory_records, lambda v: (v.get('cluster_id'), v.get('vm_uuid')))
    cpu = newest(cpu_records, lambda v: (v.get('cluster_id'), v.get('vm_uuid')))
    io = newest(vsd_records, lambda v: (v.get('cluster_id'), v.get('vsd_uuid')))
    sizes = newest(disk_records, lambda v: (v.get('cluster_id'), v.get('vsd_uuid')))
    disks: dict[tuple, list] = {}
    iops: dict[tuple, list] = {}
    for (cid, vsd), row in io.items():
        vm = row['tags'].get('vm_uuid')
        size = sizes.get((cid, vsd), {})
        if (row['tags'].get('vsd_type') or '').upper() != 'IDE_CDROM':
            disks.setdefault((cid, vm), []).append({
                'name': row['tags'].get('vsd_name'), 'type': row['tags'].get('vsd_type'),
                'capacity_bytes': _num(size.get('capacity_bytes'), int), 'allocated_bytes': _num(size.get('allocation_bytes'), int)})
        acc = iops.setdefault((cid, vm), [0.0, 0.0])
        acc[0] += _num(row.get('read_iops')) or 0.0
        acc[1] += _num(row.get('write_iops')) or 0.0
    by_index = {(cid, v.get('uuid')): v for cid, lst in index.items() for v in lst or []}
    out = []
    for (cid, uuid), row in inv.items():
        t = row['tags']
        ix = by_index.get((cid, uuid))
        state = (t.get('vm_state') or 'UNKNOWN').lower()
        io_sum = iops.get((cid, uuid))
        out.append({
            'cluster_id': cid, 'vm_uuid': uuid, 'name': (ix or {}).get('name') or t.get('vm_name'),
            'state': state, 'node_uuid': t.get('node_uuid') if t.get('node_uuid') not in (None, 'unknown') else None,
            'tags': (ix or {}).get('tags') if ix else ([t['vm_tag']] if t.get('vm_tag') else []),
            'description': (ix or {}).get('description') if ix else None,
            'os': t.get('vm_os') or None,
            'machine_type': (ix or {}).get('machine') or None if ix else None,
            'vcpu': _num(row.get('num_vcpu'), int), 'memory_bytes': _num(row.get('mem_bytes'), int),
            'disks': sorted(disks.get((cid, uuid), []), key=lambda d: d['name'] or ''),
            'nics': _nics(ix),
            'snapshot_count': _num(row.get('snapshot_count'), int),
            'current': {'cpu_ratio': _ratio(cpu.get((cid, uuid), {}).get('cpu_usage')) if state == 'running' else 0.0,
                        'read_iops': round(io_sum[0], 1) if io_sum else None,
                        'write_iops': round(io_sum[1], 1) if io_sum else None},
            'as_of': row['_time'],
        })
    out.sort(key=lambda v: (v['cluster_id'], (v['name'] or '').lower(), v['vm_uuid']))
    return out


def _nics(ix: dict | None) -> list[dict] | None:
    """Per NIC its MAC, VLAN and the addresses the guest agent reports. None when the index has no row for the VM."""
    if not ix:
        return None
    return [{'mac': n.get('mac'), 'vlan': _num(n.get('vlan'), int), 'ipv4': list(n.get('ipv4') or [])}
            for n in ix.get('nics') or []]


def freshness(node_records) -> dict[str, datetime]:
    """Per cluster the newest node sample: when the collector last wrote it."""
    out: dict[str, datetime] = {}
    for when, values in node_records:
        cid = values.get('cluster_id')
        if cid and (cid not in out or when > out[cid]):
            out[cid] = when
    return out
