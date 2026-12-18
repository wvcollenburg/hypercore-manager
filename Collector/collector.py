import os
import time
import threading
import requests
import warnings
from urllib3.exceptions import InsecureRequestWarning
from influxdb_client import InfluxDBClient, Point
from influxdb_client.client.write_api import SYNCHRONOUS
import config_db
import cluster_registry
import hcm_crypto
import hypercore_tasks
import hypercore_session

# clusters are registered in the dashboard (config.clusters); nothing cluster-specific
# comes from the environment any more. self-signed certificates are the norm on
# HyperCore, so the warning is silenced once for the process
warnings.simplefilter('ignore', InsecureRequestWarning)
INFLUX_URL = os.getenv('INFLUX_URL')
INFLUX_TOKEN = os.getenv('INFLUX_TOKEN')
INFLUX_ORG = os.getenv('INFLUX_ORG')
INFLUX_BUCKET = os.getenv('INFLUX_BUCKET')

# how often the supervisor reconciles its workers with the cluster registry
REGISTRY_POLL_SECONDS = 60

# tunables are seeded on startup and re-read from config_db each loop iteration


def _ts():
    return time.strftime('%H:%M:%S')


def fetch_data(hc, endpoint):
    """GET through the cluster session (re-login on 401, failover to another node when the
    current one stops answering)."""
    return hc.get_json(endpoint, timeout=15)


def fetch_safe(hc, endpoint, default=None):
    """Fetch with graceful fallback — returns default on failure instead of crashing."""
    try:
        return fetch_data(hc, endpoint)
    except Exception as e:
        print(f"[{_ts()}] Warning: Failed to fetch {endpoint}: {e}")
        return default if default is not None else []


def write_with_retry(write_api, bucket, points, max_retries=3, retry_delay=5):
    """Attempts to write points to InfluxDB with retries on transient failures."""
    for attempt in range(1, max_retries + 1):
        try:
            write_api.write(bucket=bucket, record=points)
            return True
        except Exception as e:
            if attempt < max_retries:
                print(f"[{time.strftime('%H:%M:%S')}] InfluxDB write failed (attempt {attempt}/{max_retries}): {e}. Retrying in {retry_delay}s...")
                time.sleep(retry_delay)
            else:
                print(f"[{time.strftime('%H:%M:%S')}] InfluxDB write failed after {max_retries} attempts: {e}. Dropping {len(points)} points.")
                return False


def collect_fast(cid, nodes, vms, vm_stats, node_info_map):
    """Collects high-frequency metrics: node performance, VM performance, drive health, VSD I/O."""
    points = []

    # =========================================================================
    # nodes — system memory, capacity, network status
    # =========================================================================
    for node in nodes:
        node_uuid = node.get('uuid', 'unknown')
        peer_id = str(node.get('peerID', 'unknown'))
        lan_ip = node.get('lanIP', 'unknown')
        node_info_map[node_uuid] = {'peer_id': peer_id, 'lan_ip': lan_ip}

        p = Point("node_metrics").tag("cluster_id", cid) \
            .tag("node_uuid", node_uuid) \
            .tag("node_peer_id", peer_id) \
            .tag("node_lan_ip", lan_ip) \
            .field("cpu_usage", float(node.get('cpuUsage', 0))) \
            .field("total_mem_usage_bytes", int(node.get('totalMemUsageBytes', 0))) \
            .field("system_mem_usage_bytes", int(node.get('systemMemUsageBytes', 0))) \
            .field("mem_usage_percentage", float(node.get('memUsagePercentage', 0))) \
            .field("mem_size", int(node.get('memSize', 0))) \
            .field("capacity_bytes", int(node.get('capacity', 0))) \
            .field("num_threads", int(node.get('numThreads', 0))) \
            .field("num_cores", int(node.get('numCores', 0))) \
            .field("num_sockets", int(node.get('numSockets', 0))) \
            .field("network_online", node.get('networkStatus') == 'ONLINE') \
            .field("virtualization_online", bool(node.get('virtualizationOnline', False))) \
            .field("allow_running_vms", bool(node.get('allowRunningVMs', True)))
        points.append(p)

        # --- physical drives ---
        for drive in node.get('drives', []):
            p_drive = Point("drive_metrics").tag("cluster_id", cid) \
                .tag("node_uuid", node_uuid) \
                .tag("node_peer_id", peer_id) \
                .tag("drive_uuid", drive.get('uuid', 'unknown')) \
                .tag("drive_slot", str(drive.get('slot', 'unknown'))) \
                .tag("drive_type", str(drive.get('type', 'unknown'))) \
                .tag("drive_serial", drive.get('serialNumber', 'unknown')) \
                .field("capacity_bytes", int(drive.get('capacityBytes', 0))) \
                .field("used_bytes", int(drive.get('usedBytes', 0))) \
                .field("error_count", int(drive.get('errorCount', 0))) \
                .field("reallocated_sectors", int(drive.get('reallocatedSectors', 0))) \
                .field("is_healthy", bool(drive.get('isHealthy', False)))

            if drive.get('hasTemperature'):
                p_drive.field("temperature", int(drive.get('temperature', 0)))
            if drive.get('hasMaxTemperature'):
                p_drive.field("max_temperature", int(drive.get('maxTemperature', 0)))
            if drive.get('hasTemperatureThreshold'):
                p_drive.field("temperature_threshold", int(drive.get('temperatureThreshold', 0)))

            points.append(p_drive)

    # =========================================================================
    # VM info map — used by stats and block/net device sections
    # =========================================================================
    vm_info_map = {}
    vsd_info_map = {}

    for vm in vms:
        vm_uuid = vm.get('uuid')
        current_node_uuid = vm.get('nodeUUID', 'unknown')
        node_info = node_info_map.get(current_node_uuid, {'peer_id': 'unknown', 'lan_ip': 'unknown'})

        raw_tags = vm.get('tags', '')
        first_tag = raw_tags.split(',')[0].strip() if raw_tags else ''

        net_devs = vm.get('netDevs', [])
        primary_vlan = str(net_devs[0].get('vlan', 0)) if net_devs else '0'

        vm_info_map[vm_uuid] = {
            "name": vm.get('name', 'Unknown'),
            "node_uuid": current_node_uuid,
            "node_peer_id": node_info['peer_id'],
            "first_tag": first_tag,
            "primary_vlan": primary_vlan,
            "state": vm.get('state', 'UNKNOWN'),
            "num_vcpu": vm.get('numVCPU', 0),
            "mem": vm.get('mem', 0),
            "os": vm.get('operatingSystem', ''),
            "description": vm.get('description', ''),
            "snapshot_count": len(vm.get('snapUUIDs', [])),
            # a replication target: the uuid of its source VM (on the source cluster); empty for every other VM
            "source": vm.get('sourceVirDomainUUID') or '',
        }

        for block_dev in vm.get('blockDevs', []):
            bd_uuid = block_dev.get('uuid')
            bd_name = block_dev.get('name', '')
            bd_type = block_dev.get('type', 'unknown')
            vsd_info_map[bd_uuid] = {
                "name": bd_name if bd_name else bd_type,
                "type": bd_type,
                "capacity": block_dev.get('capacity', 0),
                "allocation": block_dev.get('allocation', 0),
                "physical": block_dev.get('physical', 0),
                "slot": block_dev.get('slot', -1),
                "cache_mode": block_dev.get('cacheMode', 'unknown'),
            }

    # =========================================================================
    # VM metrics — performance from VirDomainStats
    # =========================================================================
    for stat in vm_stats:
        vm_uuid = stat.get('uuid')
        vm_info = vm_info_map.get(vm_uuid, {
            "name": "Unknown", "node_uuid": "unknown", "node_peer_id": "unknown",
            "first_tag": "", "primary_vlan": "0"
        })

        p_vm = Point("vm_metrics").tag("cluster_id", cid) \
            .tag("vm_uuid", vm_uuid) \
            .tag("vm_name", vm_info['name']) \
            .tag("node_uuid", vm_info['node_uuid']) \
            .tag("node_peer_id", vm_info['node_peer_id']) \
            .tag("vm_tag", vm_info['first_tag']) \
            .tag("vm_vlan", vm_info['primary_vlan']) \
            .field("cpu_usage", float(stat.get('cpuUsage', 0))) \
            .field("rx_bit_rate", int(stat.get('rxBitRate', 0))) \
            .field("tx_bit_rate", int(stat.get('txBitRate', 0)))
        points.append(p_vm)

        # --- VSD I/O metrics ---
        for vsd in stat.get('vsdStats', []):
            vsd_uuid = vsd.get('uuid')
            rates = vsd.get('rates', [])
            vsd_info = vsd_info_map.get(vsd_uuid, {"name": "unknown", "type": "unknown"})

            if rates:
                r = rates[0]
                p_vsd = Point("vsd_metrics").tag("cluster_id", cid) \
                    .tag("vm_uuid", vm_uuid) \
                    .tag("vm_name", vm_info['name']) \
                    .tag("node_uuid", vm_info['node_uuid']) \
                    .tag("node_peer_id", vm_info['node_peer_id']) \
                    .tag("vsd_uuid", vsd_uuid) \
                    .tag("vsd_name", vsd_info['name']) \
                    .tag("vsd_type", vsd_info['type']) \
                    .field("read_kbps", int(r.get('readKibibytesPerSecond', 0))) \
                    .field("write_kbps", int(r.get('writeKibibytesPerSecond', 0))) \
                    .field("read_latency_us", int(r.get('meanReadLatencyMicroseconds', 0))) \
                    .field("write_latency_us", int(r.get('meanWriteLatencyMicroseconds', 0))) \
                    .field("read_iops", int(r.get('millireadsPerSecond', 0)) / 1000) \
                    .field("write_iops", int(r.get('milliwritesPerSecond', 0)) / 1000) \
                    .field("mean_read_size_bytes", int(r.get('meanReadSizeBytes', 0))) \
                    .field("mean_write_size_bytes", int(r.get('meanWriteSizeBytes', 0)))
                points.append(p_vsd)

    # =========================================================================
    # VM inventory — per-cycle snapshot for power state, resources, snapshot counts
    # =========================================================================
    for vm_uuid, info in vm_info_map.items():
        vsd_info = vsd_info_map  # for block device capacity lookup
        p_inv = Point("vm_inventory").tag("cluster_id", cid) \
            .tag("vm_uuid", vm_uuid) \
            .tag("vm_name", info['name']) \
            .tag("node_uuid", info['node_uuid']) \
            .tag("node_peer_id", info['node_peer_id']) \
            .tag("vm_tag", info['first_tag']) \
            .tag("vm_vlan", info['primary_vlan']) \
            .tag("vm_state", info.get('state', 'UNKNOWN')) \
            .tag("vm_os", info.get('os', '')) \
            .tag("vm_source", info.get('source', '')) \
            .field("num_vcpu", int(info.get('num_vcpu', 0))) \
            .field("mem_bytes", int(info.get('mem', 0))) \
            .field("snapshot_count", int(info.get('snapshot_count', 0)))
        points.append(p_inv)

    # =========================================================================
    # block device inventory — capacity and allocation tracking
    # =========================================================================
    for bd_uuid, bd_info in vsd_info_map.items():
        p_bd = Point("block_device_metrics").tag("cluster_id", cid) \
            .tag("vsd_uuid", bd_uuid) \
            .tag("vsd_name", bd_info['name']) \
            .tag("vsd_type", bd_info['type']) \
            .tag("cache_mode", bd_info.get('cache_mode', 'unknown')) \
            .field("capacity_bytes", int(bd_info.get('capacity', 0))) \
            .field("allocation_bytes", int(bd_info.get('allocation', 0))) \
            .field("physical_bytes", int(bd_info.get('physical', 0))) \
            .field("slot", int(bd_info.get('slot', -1)))
        points.append(p_bd)

    return points, vm_info_map


# a condition whose fields did not change is written again after this long, so the dashboard's
# active-alert query (the last point of the past hour) and history (distinct set/clear times plus
# the latest point) read exactly what they did when every condition was written every slow poll
CONDITION_HEARTBEAT_SECONDS = 1800


def condition_points(cid, conditions, state=None, now=None):
    """condition_metrics points for the user-visible conditions: each SET or not (the dashboard
    takes the latest point per condition, so one that clears must be written as value=false or it
    would stay lit). lastSetTime / lastClearTime (ms) give each episode HyperCore's exact start and
    end. With `state` (a dict kept per cluster between polls) a condition is written only when one
    of its fields changed or its last point is CONDITION_HEARTBEAT_SECONDS old; writing every
    condition every 300 s made the alert-history queries slow on real clusters."""
    now = time.time() if now is None else now
    points = []
    for cond in conditions or []:
        if not cond.get('userVisible', False):
            continue
        tags = {
            'condition_name': cond.get('name', 'unknown'), 'node_uuid': cond.get('nodeUUID', ''),
            'node_lan_ip': cond.get('nodeLANIP', ''), 'severity': cond.get('severity', 'INFO'),
        }
        fields = {
            'value': bool(cond.get('value', False)), 'is_ok': bool(cond.get('isOK', True)),
            'is_expired': bool(cond.get('isExpired', False)), 'description': cond.get('description', ''),
            'last_set_time': int(cond.get('lastSetTime') or 0), 'last_clear_time': int(cond.get('lastClearTime') or 0),
            'tags': ','.join(str(t) for t in (cond.get('tags') or [])),
        }
        if state is not None:
            key = (tags['condition_name'], tags['node_uuid'])
            sig = (tuple(sorted(tags.items())), tuple(sorted(fields.items())))
            prev = state.get(key)
            if prev and prev[0] == sig and now - prev[1] < CONDITION_HEARTBEAT_SECONDS:
                continue
            state[key] = (sig, now)
        p = Point("condition_metrics").tag("cluster_id", cid)
        for k, v in tags.items():
            p = p.tag(k, v)
        for k, v in fields.items():
            p = p.field(k, v)
        points.append(p)
    return points


REPL_STALL_SECONDS = 3600       # replication with data waiting that did not move for an hour: stalled
_REPL_STATE: dict = {}          # (cluster, replication uuid) -> what the last poll saw; lost on a restart (fine)


def _snap(ref, snap_ts: dict):
    """(uuid, timestamp) of a progress snapshot: the spec embeds the VirDomainSnapshot, a uuid is taken too."""
    if isinstance(ref, dict):
        return ref.get('uuid'), ref.get('timestamp') or snap_ts.get(ref.get('uuid'))
    return ref, snap_ts.get(ref) if ref else None


def replication_movement(state: dict, key, progress: dict, snap_ts: dict, now: int):
    """(last replicated snapshot time, last movement, stalled) of one replication (public API 3.15).

    The progress names the snapshot being sent (snapshotTo) and the one before it (snapshotFrom). Complete
    (everything sent): snapshotTo is the newest replicated snapshot, else snapshotFrom is. It moves when a newer
    snapshot is being sent or more blocks went out since the last poll; with nothing waiting it counts as moving
    (an idle VM may get no new replication snapshot, which is no problem). Progress HyperCore marks as not to be
    trusted (valid 0) is no evidence either way: it never makes a stall. Stalled: data waiting, an hour still."""
    diff = int(progress.get('blockCountDiff') or 0)
    sent = int(progress.get('blockCountSent') or 0)
    to, to_ts = _snap(progress.get('snapshotTo'), snap_ts)
    frm, frm_ts = _snap(progress.get('snapshotFrom'), snap_ts)
    trusted = progress.get('valid') not in (0, False)
    in_sync = diff == 0 or sent >= diff
    prev = state.get(key)
    if not trusted:
        last = prev['last'] if prev else None
        moved = True
    else:
        last = to_ts if in_sync else frm_ts
        moved = prev is None or in_sync or to != prev['to'] or sent > prev['sent']
    moved_at = now if moved else prev['moved']
    state[key] = {'to': to, 'sent': sent, 'moved': moved_at, 'last': last}
    return (last or None), moved_at, now - moved_at >= REPL_STALL_SECONDS


def collect_slow(cid, hc, node_info_map, cond_state=None):
    """Collects low-frequency data: snapshots, replication, cluster info, conditions."""
    points = []

    # =========================================================================
    # cluster info — version tracking, name
    # =========================================================================
    cluster = fetch_safe(hc, "/Cluster")
    for c in cluster:
        if isinstance(c, dict) and c.get('uuid'):
            node_info_map['__hc_cluster_uuid__'] = c['uuid']
            node_info_map['__hc_version__'] = c.get('icosVersion') or None
        p = Point("cluster_metrics").tag("cluster_id", cid) \
            .tag("cluster_uuid", c.get('uuid', 'unknown')) \
            .tag("cluster_name", c.get('clusterName', 'unknown')) \
            .field("icos_version", c.get('icosVersion', 'unknown'))
        points.append(p)

    # =========================================================================
    # snapshots — per-VM snapshot tracking
    # =========================================================================
    snapshots = fetch_safe(hc, "/VirDomainSnapshot")
    snap_by_vm = {}
    snap_ts = {sn.get('uuid'): sn.get('timestamp') or 0 for sn in snapshots if isinstance(sn, dict)}
    for snap in snapshots:
        dom_uuid = snap.get('domainUUID', 'unknown')
        if dom_uuid not in snap_by_vm:
            snap_by_vm[dom_uuid] = {'count': 0, 'total_block_diff': 0, 'latest_timestamp': 0}
        snap_by_vm[dom_uuid]['count'] += 1
        snap_by_vm[dom_uuid]['total_block_diff'] += snap.get('blockCountDiff', 0)
        ts = snap.get('timestamp', 0)
        if ts > snap_by_vm[dom_uuid]['latest_timestamp']:
            snap_by_vm[dom_uuid]['latest_timestamp'] = ts

    for vm_uuid, snap_info in snap_by_vm.items():
        p = Point("snapshot_metrics").tag("cluster_id", cid) \
            .tag("vm_uuid", vm_uuid) \
            .field("snapshot_count", snap_info['count']) \
            .field("total_block_diff", snap_info['total_block_diff']) \
            .field("latest_snapshot_timestamp", snap_info['latest_timestamp'])
        points.append(p)

    # =========================================================================
    # replication — progress tracking
    # =========================================================================
    replications = fetch_safe(hc, "/VirDomainReplication")
    remote = {}
    if replications:
        for conn in fetch_safe(hc, "/RemoteClusterConnection"):
            if isinstance(conn, dict):
                remote[conn.get('uuid')] = (conn.get('remoteClusterInfo') or {}).get('uuid') or ''
    now = int(time.time())
    for rep in replications:
        progress = rep.get('progress') or {}
        key = (cid, rep.get('uuid', 'unknown'))
        last, moved, stalled = replication_movement(_REPL_STATE, key, progress, snap_ts, now)
        p = Point("replication_metrics").tag("cluster_id", cid) \
            .tag("replication_uuid", rep.get('uuid', 'unknown')) \
            .tag("source_vm_uuid", rep.get('sourceDomainUUID', 'unknown')) \
            .tag("enabled", str(rep.get('enable', False)).lower()) \
            .tag("target_vm_uuid", rep.get('targetDomainUUID') or '') \
            .tag("target_cluster_uuid", remote.get(rep.get('connectionUUID'), '')) \
            .field("label", rep.get('label', '')) \
            .field("percent_complete", int(progress.get('percentComplete', 0))) \
            .field("block_count_diff", int(progress.get('blockCountDiff', 0))) \
            .field("block_count_sent", int(progress.get('blockCountSent', 0))) \
            .field("last_replicated", int(last or 0)) \
            .field("last_movement", int(moved)) \
            .field("stalled", bool(stalled and rep.get('enable', False)))
        points.append(p)

    # =========================================================================
    # conditions — cluster health alerts
    # =========================================================================
    points.extend(condition_points(cid, fetch_safe(hc, "/Condition"), cond_state))

    return points


INFLUX_PRIMARY_RETENTION = int(os.getenv('INFLUX_PRIMARY_RETENTION', 365))


def set_bucket_retention(influx_client):
    """Sets retention on the primary bucket once at startup via the InfluxDB API."""
    # wait for InfluxDB to be ready
    print(f"[{time.strftime('%H:%M:%S')}] Waiting for InfluxDB to be ready...")
    for attempt in range(1, 61):
        try:
            influx_client.ping()
            print(f"[{time.strftime('%H:%M:%S')}] InfluxDB is ready.")
            break
        except Exception:
            if attempt % 10 == 0:
                print(f"[{time.strftime('%H:%M:%S')}] Still waiting for InfluxDB... ({attempt}s)")
            time.sleep(1)
    else:
        print(f"[{time.strftime('%H:%M:%S')}] WARNING: InfluxDB not reachable after 60s, skipping retention config.")
        return

    retention_seconds = INFLUX_PRIMARY_RETENTION * 86400
    try:
        buckets_api = influx_client.buckets_api()
        bucket = buckets_api.find_bucket_by_name(INFLUX_BUCKET)
        if bucket:
            bucket.retention_rules = [{"type": "expire", "everySeconds": retention_seconds}]
            buckets_api.update_bucket(bucket=bucket)
            print(f"[{time.strftime('%H:%M:%S')}] Bucket '{INFLUX_BUCKET}' retention set to {INFLUX_PRIMARY_RETENTION} days.")
        else:
            print(f"[{time.strftime('%H:%M:%S')}] WARNING: Bucket '{INFLUX_BUCKET}' not found, skipping retention config.")
    except Exception as e:
        print(f"[{time.strftime('%H:%M:%S')}] WARNING: Could not set bucket retention: {e}")


class ClusterWorker(threading.Thread):
    """One polling loop per registered cluster. Stops when its event is set."""

    def __init__(self, cluster, write_api, stop_event):
        super().__init__(name=f"collector-{cluster.name}", daemon=True)
        self.cluster = cluster
        self.cid = cluster.cluster_id
        self.write_api = write_api
        self.stop = stop_event
        self.wake = threading.Event()        # set to poll now (inventory_listener) or to stop without waiting
        username, password = cluster_registry.credentials(self.cid)
        self.hc = hypercore_session.ClusterSession(
            self.cid, username, password, bool(cluster.verify_tls), service='collector', name=cluster.name,
            seed=cluster.host, logger=lambda msg: print(f"[{_ts()}] [{cluster.name}] {msg}"))
        self._worker_started = time.time()
        self._seen_moves: set[str] = set()
        self._nodes_sig = None          # last node list stored in the registry (uuid, ip, status, ...)
        self._nodes_stored_at = 0.0
        self._cond_state: dict = {}     # (condition, node) -> (fields last written, when)

    def log(self, msg):
        print(f"[{_ts()}] [{self.cluster.name}] {msg}")

    @property
    def base_url(self):
        return self.hc.base_url

    def _login(self):
        self.hc.login()

    def _store_nodes(self, nodes, slow_poll_interval):
        """Keep the registry's node table current: written when the node list or a node's
        status changes, and at least once per slow poll so last_seen_at keeps moving."""
        sig = tuple(sorted((str(n.get('uuid')), str(n.get('lanIP')), str(n.get('networkStatus')),
                            str(n.get('currentDisposition')), bool(n.get('allowRunningVMs')),
                            bool(n.get('virtualizationOnline'))) for n in nodes or []))
        if sig != self._nodes_sig or time.time() - self._nodes_stored_at >= slow_poll_interval:
            cluster_registry.upsert_nodes(self.cid, nodes, seed_host=self.cluster.host)
            self._nodes_sig, self._nodes_stored_at = sig, time.time()

    def _poll_tasks(self, points):
        """REST v2 task feed: keep the cluster's active and recent tasks in Postgres for the
        dashboard and turn moves we did not make into 'external' migration-log events."""
        try:
            active = hypercore_tasks.fetch_tasks(self.hc.session, self.hc.base_url, active_only=True, limit=200)
            recent = hypercore_tasks.fetch_tasks(self.hc.session, self.hc.base_url, limit=40)
        except Exception as e:
            self.log(f"REST v2 task feed unavailable: {e}")
            return
        rows = {}
        for t in recent + active:
            r = hypercore_tasks.normalise(t)
            if r['task_tag']:
                rows[r['task_tag']] = r
        cid = self.cid
        cluster_registry.record_tasks(cid, list(rows.values()))
        cluster_registry.settle_stale_tasks(cid, {str(t.get('taskTag')) for t in active})
        for t in recent:
            ev = hypercore_tasks.move_event(t)
            if not ev or ev['task_tag'] in self._seen_moves:
                continue
            self._seen_moves.add(ev['task_tag'])
            if not ev['time'] or ev["time"].timestamp() < self._worker_started - 120:
                continue                         # history from before this worker started
            points.append(Point("migration_events").tag("cluster_id", cid).tag("engine", "external").tag("mode", "external")
                          .tag("dry_run", "false").tag("vm_name", ev['vm_name']).tag("source_ip", ev['source_ip'])
                          .tag("target_ip", ev['target_ip']).field("vm_uuid", ev['vm_uuid'])
                          .field("reason", f"HyperCore task {ev['task_tag']}").field("task_tag", ev['task_tag']).time(ev['time']))

    def run(self):
        self.log(f"Worker started for {self.cluster.host} (registered address)")
        try:
            self._login()
            self.log(f"Logged in on {self.hc.host}")
        except Exception as e:
            self.log(f"Initial login failed: {e}")
            cluster_registry.mark_error(self.cid, f"login failed: {e}")

        last_slow_poll = 0
        node_info_map = {}
        follow_up = 0

        while not self.stop.is_set():
            # re-read tunables each iteration — picks up live dashboard changes
            poll_interval      = config_db.get('POLL_INTERVAL', self.cid)        or 30
            slow_poll_interval = config_db.get('SLOW_POLL_INTERVAL', self.cid)   or 300
            write_retries      = config_db.get('INFLUX_WRITE_RETRIES', self.cid) or 3
            retry_delay        = config_db.get('INFLUX_RETRY_DELAY', self.cid)   or 5

            conditions_unwritten = False
            try:
                nodes = fetch_data(self.hc, "/Node")
                vms = fetch_data(self.hc, "/VirDomain")
                vm_stats = fetch_data(self.hc, "/VirDomainStats")
                self._store_nodes(nodes, slow_poll_interval)

                fast_points, vm_info_map = collect_fast(self.cid, nodes, vms, vm_stats, node_info_map)

                slow_points = []
                if time.time() - last_slow_poll >= slow_poll_interval:
                    slow_points = collect_slow(self.cid, self.hc, node_info_map, self._cond_state)
                    conditions_unwritten = True
                    last_slow_poll = time.time()
                    # pick up a changed API switch and (unless v1 is forced) re-probe REST v2
                    fresh = cluster_registry.get(self.cid)
                    if fresh:
                        self.cluster = fresh
                    v2 = cluster_registry.probe_v2(self.hc.session, self.hc.base_url) if self.cluster.api_version != 'v1' else None
                    try:
                        tz = cluster_registry.timezone_from_api(fetch_data(self.hc, '/TimeZone'))
                    except Exception:  # noqa: BLE001 — not worth a log line every slow poll
                        tz = None
                    cluster_registry.mark_seen(self.cid, node_info_map.get('__hc_cluster_uuid__'),
                                               api_v2_available=v2, hc_version=node_info_map.get('__hc_version__'),
                                               active_host=self.hc.host, timezone=tz)
                    if v2 is not None:
                        self.cluster.api_v2_available = v2

                all_points = fast_points + slow_points
                if self.cluster.uses_v2:
                    self._poll_tasks(all_points)
                if write_with_retry(self.write_api, INFLUX_BUCKET, all_points, write_retries, retry_delay):
                    conditions_unwritten = False
                    slow_note = f" + {len(slow_points)} slow" if slow_points else ""
                    self.log(f"Wrote {len(all_points)} datapoints ({len(fast_points)} fast{slow_note}).")

            except requests.exceptions.HTTPError as e:
                if e.response is not None and e.response.status_code == 401:
                    self.log("Session expired (401). Re-authenticating...")
                    try:
                        self._login()
                    except Exception as login_err:
                        self.log(f"Re-authentication failed: {login_err}")
                        cluster_registry.mark_error(self.cid, f"login failed: {login_err}")
                else:
                    self.log(f"HTTP Error: {e}")
                    cluster_registry.mark_error(self.cid, f"HTTP error: {e}")
            except hypercore_session.AuthFailed as e:
                self.log(f"Login refused: {e}")
                cluster_registry.mark_error(self.cid, f"login failed: {e}")
            except hypercore_session.ClusterUnreachable as e:
                self.log(f"Unreachable: {e}")
                cluster_registry.mark_error(self.cid, f"unreachable: {e}")
            except Exception as e:
                self.log(f"Unexpected Error: {e}")
                cluster_registry.mark_error(self.cid, str(e))
            if conditions_unwritten:
                self._cond_state.clear()        # nothing was stored: write every condition next slow poll

            # the next poll comes after the interval, or at once when HCM changed a VM (inventory_listener). A poked
            # poll is followed by one more after a few seconds: HyperCore still lists a deleted VM for a moment
            # after its delete task completes (WDvCN11, 2026-11-22)
            poked = self.wake.wait(follow_up if follow_up else poll_interval)
            self.wake.clear()
            follow_up = POKE_FOLLOW_UP_SECONDS if poked else 0

        self.hc.close()
        self.log("Worker stopped")


INVENTORY_CHANNEL = 'hcm_inventory'      # backup/db.py poke_inventory()
POKE_FOLLOW_UP_SECONDS = 5


def inventory_listener(workers: dict, stop: threading.Event, connect=None) -> None:
    """LISTEN for 'poll this cluster now' (sent when a VM change set or a restore finishes in HCM) and wake that
    cluster's worker, so a deleted or new VM shows in the dashboard within seconds instead of the next poll.
    Reconnects after a database outage; without the database the workers simply poll on their interval."""
    import select
    connect = connect or cluster_registry._connect
    delay = 5
    while not stop.is_set():
        conn = None
        try:
            conn = connect()
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute(f'LISTEN {INVENTORY_CHANNEL}')
            delay = 5
            while not stop.is_set():
                if select.select([conn], [], [], 5)[0]:
                    conn.poll()
                    while conn.notifies:
                        cid = conn.notifies.pop(0).payload
                        entry = workers.get(cid)
                        if entry:
                            entry[0].wake.set()
        except Exception as e:                           # noqa: BLE001 — the interval polls go on regardless
            print(f"[{_ts()}] Inventory listener: {e}; retrying in {delay} s")
            stop.wait(delay)
            delay = min(delay * 2, 300)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:                        # noqa: BLE001
                    pass


def main():
    print("Start HyperCore Collector (multi-cluster)...")

    config_db.seed_from_env()

    influx_client = InfluxDBClient(url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG)
    write_api = influx_client.write_api(write_options=SYNCHRONOUS)

    set_bucket_retention(influx_client)

    if not hcm_crypto.key_configured():
        print(f"[{_ts()}] ERROR: {hcm_crypto.ENV_VAR} is not set — stored cluster credentials cannot be "
              f"decrypted. Set it in .env (install.py generates one) and restart.")

    workers = {}
    last_idle_notice = 0
    listener_stop = threading.Event()
    threading.Thread(target=inventory_listener, args=(workers, listener_stop), name='inventory-listener', daemon=True).start()

    try:
        while True:
            try:
                clusters = {c.cluster_id: c for c in cluster_registry.list_enabled()}
            except Exception as e:
                print(f"[{_ts()}] Registry unavailable: {e}")
                clusters = None

            if clusters is not None:
                # stop workers for clusters that were disabled, removed or re-credentialed
                for cid, (worker, ev) in list(workers.items()):
                    c = clusters.get(cid)
                    if c is None or c.updated_at != worker.cluster.updated_at:
                        ev.set()
                        worker.wake.set()
                        del workers[cid]
                for cid, c in clusters.items():
                    # a worker that ended on its own (an exception nothing caught) is replaced, as the
                    # balancer does: without this its cluster stays without metrics until a restart
                    if cid in workers and not workers[cid][0].is_alive():
                        print(f"[{_ts()}] Collector for {c.name} stopped unexpectedly; starting it again.")
                        del workers[cid]
                    if cid not in workers:
                        ev = threading.Event()
                        w = ClusterWorker(c, write_api, ev)
                        w.start()
                        workers[cid] = (w, ev)
                if not clusters and time.time() - last_idle_notice > 300:
                    print(f"[{_ts()}] No clusters registered yet — add one in the dashboard (Settings → Clusters).")
                    last_idle_notice = time.time()

            time.sleep(REGISTRY_POLL_SECONDS)

    except KeyboardInterrupt:
        pass
    finally:
        listener_stop.set()
        for w, ev in workers.values():
            ev.set()
            w.wake.set()
        for w, _ in workers.values():
            w.join(timeout=5)


if __name__ == "__main__":
    main()
