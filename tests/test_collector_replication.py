"""Collector/collector.py — replication movement for the public API (spec 3.15): the newest replicated snapshot,
when it last moved, and stalled after an hour with data waiting and nothing moving."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location('hcm_collector_repl', ROOT / 'Collector' / 'collector.py')
collector = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(collector)

SNAPS = {'s1': 1000, 's2': 2000, 's3': 3000}
K = ('c1', 'r1')


def _p(frm, to, diff, sent, valid=True):
    return {'snapshotFrom': frm, 'snapshotTo': to, 'blockCountDiff': diff, 'blockCountSent': sent, 'valid': valid}


def test_in_sync_is_movement_and_names_the_snapshot_sent():
    st = {}
    assert collector.replication_movement(st, K, _p('s1', 's2', 100, 100), SNAPS, 10_000) == (2000, 10_000, False)
    # an idle VM: no new snapshot for hours, nothing waiting: never stalled
    assert collector.replication_movement(st, K, _p('s1', 's2', 100, 100), SNAPS, 30_000) == (2000, 30_000, False)


def test_data_waiting_that_moves_is_not_stalled():
    st = {}
    collector.replication_movement(st, K, _p('s2', 's3', 1000, 10), SNAPS, 0)
    last, moved, stalled = collector.replication_movement(st, K, _p('s2', 's3', 1000, 500), SNAPS, 3000)
    assert (last, moved, stalled) == (2000, 3000, False), 'while sending, the last replicated one is snapshotFrom'
    last, moved, stalled = collector.replication_movement(st, K, _p('s2', 's3', 1000, 500), SNAPS, 3000 + 3599)
    assert not stalled and moved == 3000
    last, moved, stalled = collector.replication_movement(st, K, _p('s2', 's3', 1000, 500), SNAPS, 3000 + 3600)
    assert stalled and moved == 3000, 'an hour with data waiting and nothing sent'
    last, moved, stalled = collector.replication_movement(st, K, _p('s3', 's4', 50, 1), SNAPS, 9000)
    assert not stalled and moved == 9000, 'a newer snapshot being sent is movement'


def test_a_restart_starts_the_hour_again_and_unknown_snapshots_are_none():
    assert collector.replication_movement({}, K, _p(None, 'gone', 5, 0), SNAPS, 50)[0] is None
    assert collector.replication_movement({}, K, _p('s1', 's2', 5, 0), SNAPS, 50) == (1000, 50, False)


def test_untrusted_progress_never_makes_a_stall():
    st = {}
    collector.replication_movement(st, K, _p('s1', 's2', 100, 100), SNAPS, 0)
    last, moved, stalled = collector.replication_movement(st, K, _p(None, None, 500, 0, valid=0), SNAPS, 9000)
    assert (last, moved, stalled) == (2000, 9000, False), 'valid 0: keeps the last known, no stall'


def test_the_spec_embeds_snapshot_objects():
    st = {}
    p = _p({'uuid': 's1', 'timestamp': 1000}, {'uuid': 's2', 'timestamp': 2000}, 10, 10, valid=1)
    assert collector.replication_movement(st, K, p, {}, 100) == (2000, 100, False)
    p = _p({'uuid': 's2', 'timestamp': 2000}, {'uuid': 's3', 'timestamp': 3000}, 10, 2, valid=1)
    assert collector.replication_movement(st, K, p, {}, 200)[:2] == (2000, 200)
    assert collector.replication_movement(st, K, p, {}, 200 + 3600)[2] is True
