"""dashboard/cluster_stats.py — running VMs and storage use per cluster for the overview's cards, pure."""
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'dashboard'))
import cluster_stats as cs  # noqa: E402

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
GiB = 1024 ** 3


def _t(minutes_ago):
    return NOW - timedelta(minutes=minutes_ago)


def test_storage_is_all_drives_used_over_their_capacity():
    rows = [('a', 'd1', 'used_bytes', _t(1), 100 * GiB), ('a', 'd1', 'capacity_bytes', _t(1), 400 * GiB),
            ('a', 'd2', 'used_bytes', _t(1), 300 * GiB), ('a', 'd2', 'capacity_bytes', _t(1), 400 * GiB),
            ('b', 'd9', 'used_bytes', _t(1), 1 * GiB), ('b', 'd9', 'capacity_bytes', _t(1), 2 * GiB)]
    out = cs.build(rows, [])
    assert out['a']['storage_used_bytes'] == 400 * GiB and out['a']['storage_capacity_bytes'] == 800 * GiB
    assert out['b']['storage_used_bytes'] == 1 * GiB
    assert out['a']['vms_total'] is None            # no VM samples: no VM figures, not "0 VMs"


def test_a_drive_with_two_series_counts_once_with_its_newest_value():
    rows = [('a', 'd1', 'used_bytes', _t(10), 50 * GiB), ('a', 'd1', 'used_bytes', _t(1), 70 * GiB),
            ('a', 'd1', 'capacity_bytes', _t(10), 400 * GiB), ('a', 'd1', 'capacity_bytes', _t(1), 400 * GiB)]
    out = cs.build(rows, [])
    assert out['a']['storage_used_bytes'] == 70 * GiB and out['a']['storage_capacity_bytes'] == 400 * GiB


def test_a_vm_counts_once_in_the_state_of_its_newest_sample():
    vms = [('a', 'vm1', 'RUNNING', _t(1)),
           ('a', 'vm2', 'RUNNING', _t(9)), ('a', 'vm2', 'SHUTOFF', _t(2)),     # stopped a few minutes ago
           ('a', 'vm3', 'SHUTOFF', _t(8)), ('a', 'vm3', 'RUNNING', _t(1)),     # started a minute ago
           ('b', 'vm4', 'SHUTOFF', _t(1))]
    out = cs.build([], vms)
    assert (out['a']['vms_running'], out['a']['vms_total']) == (2, 3)
    assert (out['b']['vms_running'], out['b']['vms_total']) == (0, 1)
    assert out['a']['storage_capacity_bytes'] is None


def test_queries_name_only_the_clusters_asked_for_and_stay_recent():
    drives, vms = cs.flux_queries('metrics', ['c1', 'c"2'])
    for q in (drives, vms):
        assert 'contains(value: r["cluster_id"], set: ["c1", "c\\"2"])' in q
        assert f'range(start: -{cs.WINDOW_MINUTES}m)' in q and '|> last()' in q
    assert '"drive_metrics"' in drives and '"vm_inventory"' in vms


def test_the_figures_go_only_to_whoever_sees_the_whole_cluster():
    """Running VMs and storage are cluster-wide: a user with only some VMs of a cluster must not get them."""
    src = (Path(__file__).resolve().parent.parent / 'dashboard' / 'app.py').read_text(encoding='utf-8')
    body = src[src.index('def api_clusters_list'):][:2500]
    assert re.search(r"_cluster_stats_all\(\)[\s\S]*acc\.can\('cluster\.view', c\.cluster_id\)", body)
    dockerfile = (Path(__file__).resolve().parent.parent / 'dashboard' / 'Dockerfile').read_text()
    assert 'COPY dashboard/cluster_stats.py .' in dockerfile
