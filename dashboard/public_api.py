"""
public_api.py — the public, versioned, token-authenticated API for outside tools (SOC / NOC / ITSM):
/public-api/v1/... (plans/PLAN-public-api.md, the contract in plans/SPEC-public-api-v1.md and
dashboard/openapi/public-v1.yaml).

Separate from the dashboard's own /api/: it takes only `Authorization: Bearer hcm_<id>_<secret>` (never the
session cookie: the session interface hands these paths a null session), answers RFC 9457 problems, never
names people, and only grows within v1. Reads only. Every request: the switch, the token, the source address,
the rate limit (600 a minute per client), then the route with the client's rights (rbac.Access of its role
at its place), and afterwards the usage counters.
"""
from __future__ import annotations

import base64
import json
import math
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from flask import Response, g, has_request_context, request
from werkzeug.exceptions import InternalServerError

import access_db
import api_clients_db as db
import api_tokens
import public_data
import rbac

BASE = '/public-api/v1'
API_VERSION = '1.0.0'
SPEC_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'openapi', 'public-v1.json')
TOKEN_FAILURES_PER_IP = 30            # wrong tokens from one address in LOGIN window: 429 for that address
METRICS_CACHE_SECONDS = 30            # one /metrics answer per client is reused this long (Prometheus scrapes ~60 s)
EVENT_READ_GUARD_SECONDS = 5          # only events at least this old are returned (writers commit late)
EVENT_DEFAULT_HOURS = 48              # no `since`: the last 48 hours (William, 2026-12-18)
EVENT_RETENTION_DAYS = 90
_UUID = re.compile(r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')
_VM = re.compile(r'^[0-9A-Za-z-]{1,64}$')

TITLES = {400: 'Invalid parameter', 401: 'Unauthorized', 403: 'Address not allowed', 404: 'Not found',
          405: 'Method not allowed', 429: 'Rate limited', 500: 'Internal error', 503: 'Source unavailable'}


class Problem(Exception):
    def __init__(self, status: int, detail: str = '', headers: dict | None = None):
        super().__init__(detail)
        self.status, self.detail, self.headers = status, detail, headers or {}


def problem_response(status: int, detail: str = '', headers: dict | None = None) -> Response:
    body = {'type': 'about:blank', 'title': TITLES.get(status, 'Error'), 'status': status}
    if detail:
        body['detail'] = detail
    body['instance'] = request.path
    resp = Response(json.dumps(body), status=status, mimetype='application/problem+json')
    for k, v in (headers or {}).items():
        resp.headers[k] = str(v)
    return resp


def iso(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        if v.tzinfo is None:
            v = v.replace(tzinfo=timezone.utc)
        return v.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
    if hasattr(v, 'isoformat'):
        return v.isoformat()
    return str(v)


def parse_iso(v: str, name: str) -> datetime:
    try:
        d = datetime.fromisoformat(v.replace('Z', '+00:00'))
    except (TypeError, ValueError):
        raise Problem(400, f'{name}: not an ISO-8601 time')
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def encode_cursor(d: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(d, separators=(',', ':')).encode()).decode().rstrip('=')


def decode_cursor(raw: str | None) -> dict | None:
    if not raw:
        return None
    try:
        d = json.loads(base64.urlsafe_b64decode(raw + '=' * (-len(raw) % 4)).decode())
        if isinstance(d, dict):
            return d
    except (ValueError, UnicodeDecodeError):
        pass
    raise Problem(400, 'cursor: not a cursor this API returned')


def multi(name: str) -> list[str]:
    """A filter that may repeat or hold a comma list: ?severity=critical,warning&severity=info."""
    out = []
    for v in request.args.getlist(name):
        out += [x.strip() for x in v.split(',') if x.strip()]
    return out


def uuids(name: str) -> list[str]:
    vals = multi(name)
    for v in vals:
        if not _UUID.match(v):
            raise Problem(400, f'{name}: {v[:60]!r} is not a UUID')
    return [v.lower() for v in vals]


def enum_filter(name: str, allowed) -> list[str]:
    vals = multi(name)
    bad = [v for v in vals if v not in allowed]
    if bad:
        raise Problem(400, f"{name}: unknown value {bad[0][:40]!r} (allowed: {', '.join(allowed)})")
    return vals


def bool_arg(name: str, default=None):
    v = request.args.get(name)
    if v is None:
        return default
    if v.lower() in ('true', '1', 'yes'):
        return True
    if v.lower() in ('false', '0', 'no'):
        return False
    raise Problem(400, f'{name}: true or false')


def limit_arg(default=100, maximum=1000) -> int:
    raw = request.args.get('limit')
    if raw is None:
        return default
    try:
        n = int(raw)
    except ValueError:
        raise Problem(400, 'limit: a whole number')
    if not 1 <= n <= maximum:
        raise Problem(400, f'limit: between 1 and {maximum}')
    return n


def page(items: list, as_of=None, **extra) -> dict:
    """An offset page over a list assembled in memory (the list is in a fixed order)."""
    cur = decode_cursor(request.args.get('cursor')) or {}
    start = cur.get('o', 0)
    if not isinstance(start, int) or start < 0:
        raise Problem(400, 'cursor: not a cursor this API returned')
    n = limit_arg()
    chunk = items[start:start + n]
    nxt = encode_cursor({'o': start + n}) if start + n < len(items) else None
    return {'items': chunk, 'next_cursor': nxt, 'as_of': iso(as_of or _now()), **extra}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _json(obj, status=200) -> Response:
    return Response(json.dumps(obj, default=iso), status=status, mimetype='application/json')


# ═══════════════════════════════════════════════════════════════════════════════════════════════════
def register(app, public, h: SimpleNamespace):
    """h: the dashboard's helpers — enabled_clusters(), client_ip(), pg(), influx(flux) -> [(time, values)],
    influx_bucket, vm_index_rows(cid), alert_items(cids), backup_call(method, path, body) -> (status, json),
    link_base(), hcm_version()."""

    spec_hits: dict[str, list[float]] = {}
    spec_lock = threading.Lock()

    # ── the gate ───────────────────────────────────────────────────────────────────────────────────
    @app.before_request
    def _public_api_gate():
        if not request.path.startswith('/public-api/'):
            return None
        g.pub_start = time.monotonic()
        g.pub_client = None
        if not db.api_enabled():
            return problem_response(404)
        if request.path == BASE + '/openapi.json':
            ip = h.client_ip()
            now = time.time()
            with spec_lock:
                hits = [t for t in spec_hits.get(ip, []) if now - t < 60]
                hits.append(now)
                spec_hits[ip] = hits
                if len(spec_hits) > 5000:
                    spec_hits.clear()
            if len(hits) > 60:
                return problem_response(429, 'the spec may be read 60 times a minute', {'Retry-After': 60})
            return None
        if request.method not in ('GET', 'HEAD'):
            return problem_response(405, 'v1 only reads', {'Allow': 'GET, HEAD'})
        ip = h.client_ip()
        parsed = api_tokens.parse_bearer(request.headers.get('Authorization'))
        if not parsed:
            # No token or not one of ours: not counted. Behind a reverse proxy every caller may share one
            # address, and a few bare requests must not shut out every integration (security review).
            return problem_response(401, 'a Bearer token is required', {'WWW-Authenticate': 'Bearer'})
        key_id, token = parsed
        try:
            c = db.by_key(key_id)
        except Exception:  # noqa: BLE001 — database down: refuse, never guess
            return problem_response(503, 'the user store is unavailable')
        if (not c or not api_tokens.token_matches(token, c.get('token_hash')) or not c['enabled']
                or c['expires_at'] <= _now()):
            # The address limit applies to wrong tokens only: a valid token always gets through.
            if _ip_blocked(ip):
                return problem_response(429, 'too many wrong tokens from this address', {'Retry-After': 900})
            _token_failure(f'api:{key_id}', ip)
            return problem_response(401, 'the token is not valid', {'WWW-Authenticate': 'Bearer'})
        g.pub_client = c
        g.pub_ip = ip
        g.pub_minute = 0
        if not api_tokens.ip_allowed(ip, c['ip_allowlist']):
            return problem_response(403, 'this address is not on the client\'s allowlist')
        try:
            g.pub_minute = db.count_call(c['client_id'])
        except Exception:  # noqa: BLE001
            return problem_response(503, 'the user store is unavailable')
        if g.pub_minute > api_tokens.RATE_LIMIT:
            return problem_response(429, f'more than {api_tokens.RATE_LIMIT} calls a minute',
                                    {'Retry-After': 60 - datetime.now(timezone.utc).second})
        tree = access_db.load_tree()
        g.pub_access = db.client_access(c, tree)
        g.hcm_access = g.pub_access          # helpers that ask _access() see the client's rights, never a user's
        return None

    def _ip_blocked(ip: str) -> bool:
        try:
            return db.token_failures_from(ip) >= TOKEN_FAILURES_PER_IP
        except Exception:  # noqa: BLE001 — before migration 067: no address limit
            return False

    def _token_failure(login: str, ip: str) -> None:
        try:
            import user_db
            user_db.record_login_failure(login, ip, 'api_token')
        except Exception:  # noqa: BLE001
            pass

    @app.after_request
    def _public_api_after(resp):
        if not request.path.startswith('/public-api/'):
            return resp
        resp.headers['Cache-Control'] = 'no-store'
        resp.headers['HCM-API-Version'] = API_VERSION
        resp.headers['X-Content-Type-Options'] = 'nosniff'
        c = g.get('pub_client')
        if c is not None:
            used = min(g.get('pub_minute') or 0, api_tokens.RATE_LIMIT)
            resp.headers['RateLimit-Limit'] = str(api_tokens.RATE_LIMIT)
            resp.headers['RateLimit-Remaining'] = str(max(0, api_tokens.RATE_LIMIT - used))
            resp.headers['RateLimit-Reset'] = str(60 - datetime.now(timezone.utc).second)
            last = c.get('last_used_at')
            try:
                db.record_call(c['client_id'], status=resp.status_code, ip=g.get('pub_ip') or '', method=request.method,
                               path=request.path, duration_ms=int((time.monotonic() - g.pub_start) * 1000),
                               minute_calls=g.get('pub_minute') or 0, log_calls=bool(c['log_calls']),
                               touch_last_used=(last is None or _now() - last > timedelta(seconds=60)
                                                or c.get('last_used_ip') != g.get('pub_ip')))
            except Exception:  # noqa: BLE001 — the answer goes out regardless
                app.logger.warning('public API usage not recorded', exc_info=True)
        return resp

    @app.errorhandler(Problem)
    def _problem(e: Problem):
        return problem_response(e.status, e.detail, e.headers)

    @app.errorhandler(InternalServerError)
    def _public_500(e):
        """An unexpected failure (InfluxDB down, a bug) under the API: problem+json, not the HTML page. Flask has
        logged the exception already. Elsewhere the dashboard's own behaviour stays."""
        if request.path == BASE or request.path.startswith(BASE + '/'):
            return problem_response(500, 'HCM could not answer; its log has the details')
        return e

    # ── scope ──────────────────────────────────────────────────────────────────────────────────────
    def acc() -> rbac.Access:
        return g.pub_access

    def clusters_for(perm: str) -> list:
        """Enabled clusters the client may read for `perm` (its grants are whole clusters, never VMs)."""
        a = acc()
        return [c for c in h.enabled_clusters() if perm in a.cluster_perms(c.cluster_id)]

    def require(perm: str) -> None:
        """An endpoint outside the client's role: 404, as if it did not exist (spec 5)."""
        if not acc().held_anywhere(perm):
            raise Problem(404)

    def filtered(perm: str) -> list:
        """The clusters a list covers: the client's, narrowed by ?cluster= and ?folder= (a folder counts with
        everything below it). A filter naming something outside the client's reach just matches nothing."""
        cl = clusters_for(perm)
        want_c = set(uuids('cluster'))
        want_f = uuids('folder')
        tree = acc().tree
        if want_c:
            cl = [c for c in cl if c.cluster_id in want_c]
        if want_f:
            cl = [c for c in cl if any(tree.cluster_within(c.cluster_id, f) for f in want_f)]
        return cl

    def one_cluster(cluster_id: str, perm: str):
        if not _UUID.match(cluster_id or ''):
            raise Problem(404)
        c = next((c for c in clusters_for(perm) if c.cluster_id == cluster_id.lower()), None)
        if c is None:
            raise Problem(404)
        return c

    def folder_of(cid: str) -> str | None:
        if has_request_context() and getattr(g, 'pub_access', None) is not None:
            return acc().tree.cluster_folder.get(cid)
        return None                                    # the event pass: hcm_events looks the folder up itself

    # ── data ───────────────────────────────────────────────────────────────────────────────────────
    def latest(measurement: str, fields, cids: list[str], vm_uuid=None) -> list:
        if not cids:
            return []
        return h.influx(public_data.flux_latest(h.influx_bucket, measurement, fields, cids, vm_uuid))

    def memo(name: str, fn, *args):
        """Within one request, the same lookup is made once (/metrics needs the VMs, nodes and vulnerabilities for
        both its cluster and its VM families)."""
        if not has_request_context():
            return fn(*args)
        cache = g.setdefault('pub_memo', {})
        k = (name,) + tuple(tuple(a) if isinstance(a, list) else a for a in args)
        if k not in cache:
            cache[k] = fn(*args)
        return cache[k]

    def node_data(cids: list[str]):
        return memo('node_data', _node_data, cids)

    def _node_data(cids: list[str]):
        recs = latest('node_metrics', ('cpu_usage', 'total_mem_usage_bytes', 'mem_size', 'num_threads'), cids)
        rows = []
        if cids:
            with h.pg() as conn, conn.cursor() as cur:
                cur.execute('SELECT * FROM config.cluster_nodes WHERE cluster_id = ANY(%s::uuid[])', (cids,))
                rows = [dict(r) for r in cur.fetchall()]
        return public_data.nodes(recs, rows), public_data.freshness(recs)

    def vm_data(cids: list[str], vm_uuid: str | None = None) -> list[dict]:
        return [dict(r) for r in memo('vm_data', _vm_data, cids, vm_uuid)]   # callers add keys: copies

    def _vm_data(cids: list[str], vm_uuid: str | None = None) -> list[dict]:
        inv = latest('vm_inventory', ('num_vcpu', 'mem_bytes', 'snapshot_count'), cids, vm_uuid)
        cpu = latest('vm_metrics', ('cpu_usage',), cids, vm_uuid)
        vsd = latest('vsd_metrics', ('read_iops', 'write_iops'), cids, vm_uuid)
        disk = latest('block_device_metrics', ('capacity_bytes', 'allocation_bytes'), cids)
        index = {cid: h.vm_index_rows(cid) for cid in cids}
        rows = public_data.vms(inv, cpu, vsd, disk, index)
        for r in rows:
            r['folder_id'] = folder_of(r['cluster_id'])
        return rows

    def protection(vms: list[dict]) -> tuple[dict, bool]:
        """{(cluster, vm): backup row}, and whether the backup service answered."""
        if not vms:
            return {}, True
        status, body = h.backup_call('POST', 'protection', {'vms': [
            {'cluster_id': v['cluster_id'], 'vm_uuid': v['vm_uuid'], 'vm_name': v['name']} for v in vms]})
        if status != 200 or not isinstance(body, dict):
            return {}, False
        return {(r['cluster_id'], r['vm_uuid']): r for r in body.get('vms') or []}, True

    def vuln_rows(cids: list[str], vm_uuid=None) -> tuple[list[dict], bool]:
        return memo('vuln_rows', _vuln_rows, cids, vm_uuid)

    def _vuln_rows(cids: list[str], vm_uuid=None) -> tuple[list[dict], bool]:
        if not cids:
            return [], True
        status, body = h.backup_call('POST', 'public/vuln-summary', {'clusters': cids, 'vm_uuid': vm_uuid})
        if status != 200 or not isinstance(body, dict):
            return [], False
        return body.get('vms') or [], True

    # ── 3.1 status ─────────────────────────────────────────────────────────────────────────────────
    @app.route(BASE + '/status')
    @public('public API: Bearer token, checked by public_api')
    def pub_status():
        c = g.pub_client
        cl = clusters_for('cluster.view') if acc().held_anywhere('cluster.view') else []
        _, fresh = node_data([x.cluster_id for x in cl])
        now = _now()
        out = []
        for x in cl:
            t = fresh.get(x.cluster_id)
            age = int((now - t).total_seconds()) if t else None
            out.append({'cluster_id': x.cluster_id, 'name': x.name,
                        'reachable': age is not None and age < public_data.STALE_SECONDS,
                        'last_poll': iso(t), 'data_age_seconds': age})
        return _json({'hcm_version': h.hcm_version(), 'api_version': API_VERSION, 'time': iso(now),
                      'modules': h.modules(),
                      'clusters': out,
                      'client': {'name': c['name'], 'expires_at': iso(c['expires_at'])}})

    # ── 3.2 folders ────────────────────────────────────────────────────────────────────────────────
    @app.route(BASE + '/folders')
    @public('public API: Bearer token, checked by public_api')
    def pub_folders():
        a = acc()
        tree = a.tree
        vis = a.visible_nodes()
        items = []
        for n in vis:
            parent = tree.parent.get(n)
            items.append({'folder_id': n, 'name': tree.name.get(n), 'level': tree.level.get(n),
                          'parent_id': parent if parent in vis else None, 'path': a.path(n)})
        items.sort(key=lambda f: [p.lower() for p in f['path']])
        return _json(page(items))

    # ── 3.3 clusters ───────────────────────────────────────────────────────────────────────────────
    def cluster_rows(cl: list) -> list[dict]:
        cids = [c.cluster_id for c in cl]
        nodes, fresh = node_data(cids)
        vms = vm_data(cids) if cids else []
        alerts = h.alert_items(cids) if cids else {}
        now = _now()
        out = []
        for c in cl:
            ns = nodes.get(c.cluster_id, [])
            mine = [v for v in vms if v['cluster_id'] == c.cluster_id]
            running = [v for v in mine if v['state'] == 'running']
            for n in ns:
                n['vms_running'] = sum(1 for v in running if v['node_uuid'] == n['node_uuid'])
            counts = (alerts.get(c.cluster_id) or {}).get('counts') or {'critical': 0, 'warning': 0, 'notice': 0, 'info': 0}
            t = fresh.get(c.cluster_id)
            age = (now - t).total_seconds() if t else None
            if age is None or age >= public_data.STALE_SECONDS:
                state = 'unreachable'
            elif counts.get('critical') or any(not n['online'] for n in ns if not n['witness']):
                state = 'critical'
            elif counts.get('warning'):
                state = 'warning'
            else:
                state = 'ok'
            storage = h.storage(c.cluster_id)
            out.append({
                'cluster_id': c.cluster_id, 'name': c.name, 'folder_id': c.folder_id,
                'hypercore_version': c.hc_version, 'api_version': 'v2' if getattr(c, 'uses_v2', False) else 'v1',
                'state': state,
                'nodes': {'total': len(ns), 'online': sum(1 for n in ns if n['online']),
                          'maintenance': sum(1 for n in ns if n['maintenance']), 'witness': sum(1 for n in ns if n['witness'])},
                'vms': {'total': len(mine), 'running': len(running)},
                'capacity': {
                    'storage_bytes_total': storage.get('storage_capacity_bytes'),
                    'storage_bytes_used': storage.get('storage_used_bytes'),
                    'memory_bytes_total': _sum(n['memory_bytes_total'] for n in ns if not n['witness']),
                    'memory_bytes_allocated': _sum(v['memory_bytes'] for v in running),
                    'vcpu_allocated': _sum(v['vcpu'] for v in running),
                    'cpu_threads': _sum(n['cpu_threads'] for n in ns if not n['witness']),
                },
                'alerts_open': counts,
                'last_poll': iso(t),
            })
        return out

    @app.route(BASE + '/clusters')
    @public('public API: Bearer token, checked by public_api')
    def pub_clusters():
        require('cluster.view')
        cl = sorted(filtered('cluster.view'), key=lambda c: c.name.lower())
        return _json(page(cluster_rows(cl)))

    @app.route(BASE + '/clusters/<cluster_id>')
    @public('public API: Bearer token, checked by public_api')
    def pub_cluster(cluster_id):
        require('cluster.view')
        return _json(cluster_rows([one_cluster(cluster_id, 'cluster.view')])[0])

    # ── 3.4 nodes ──────────────────────────────────────────────────────────────────────────────────
    @app.route(BASE + '/clusters/<cluster_id>/nodes')
    @public('public API: Bearer token, checked by public_api')
    def pub_nodes(cluster_id):
        require('cluster.view')
        c = one_cluster(cluster_id, 'cluster.view')
        nodes, fresh = node_data([c.cluster_id])
        ns = nodes.get(c.cluster_id, [])
        running = [v for v in vm_data([c.cluster_id]) if v['state'] == 'running']
        for n in ns:
            n['vms_running'] = sum(1 for v in running if v['node_uuid'] == n['node_uuid'])
            n.pop('_time', None)
        return _json(page(ns, as_of=fresh.get(c.cluster_id)))

    # ── 3.5 VMs ────────────────────────────────────────────────────────────────────────────────────
    def vm_rows_full(cl: list, vm_uuid: str | None = None) -> tuple[list[dict], list[str]]:
        cids = [c.cluster_id for c in cl]
        rows = vm_data(cids, vm_uuid)
        unavailable = []
        a = acc()
        prot, ok = (protection(rows) if a.held_anywhere('backup.view') else ({}, True))
        if not ok:
            unavailable.append('backup')
        vulns, ok2 = (vuln_rows(cids, vm_uuid) if a.held_anywhere('vuln.view') else ([], True))
        if not ok2:
            unavailable.append('vulnerabilities')
        vmap = {(v['cluster_id'], v['vm_uuid']): v for v in vulns}
        for r in rows:
            cid = r['cluster_id']
            p = prot.get((cid, r['vm_uuid']))
            r['protected'] = p['protected'] if (p and 'backup.view' in a.cluster_perms(cid)) else None
            r['is_backup_proxy'] = bool(p and p.get('reason') == 'backup_proxy')
            v = vmap.get((cid, r['vm_uuid']))
            r['vulnerabilities'] = ({'known_exploited': v['open']['known_exploited'], 'critical': v['open']['critical'],
                                     'high': v['open']['high']}
                                    if v and v.get('open') and 'vuln.view' in a.cluster_perms(cid) else None)
            r['as_of'] = iso(r['as_of'])
        return rows, unavailable

    @app.route(BASE + '/vms')
    @public('public API: Bearer token, checked by public_api')
    def pub_vms():
        require('vm.view')
        states = multi('state')
        tags = multi('tag')
        rows, unavailable = vm_rows_full(filtered('vm.view'))
        if states:
            rows = [r for r in rows if r['state'] in states]
        if tags:
            rows = [r for r in rows if set(tags) & set(r['tags'] or [])]
        return _json(page(rows, unavailable=unavailable))

    @app.route(BASE + '/clusters/<cluster_id>/vms/<vm_uuid>')
    @public('public API: Bearer token, checked by public_api')
    def pub_vm(cluster_id, vm_uuid):
        require('vm.view')
        c = one_cluster(cluster_id, 'vm.view')
        if not _VM.match(vm_uuid):
            raise Problem(404)
        rows, unavailable = vm_rows_full([c], vm_uuid)
        if not rows:
            raise Problem(404)
        return _json(dict(rows[0], unavailable=unavailable))

    # ── 3.6 VM metrics (history on request) ────────────────────────────────────────────────────────
    _METRIC_FIELDS = {'cpu_ratio': ('vm_metrics', 'cpu_usage', 0.01), 'rx_bits': ('vm_metrics', 'rx_bit_rate', 1),
                      'tx_bits': ('vm_metrics', 'tx_bit_rate', 1), 'read_iops': ('vsd_metrics', 'read_iops', 1),
                      'write_iops': ('vsd_metrics', 'write_iops', 1)}

    @app.route(BASE + '/clusters/<cluster_id>/vms/<vm_uuid>/metrics')
    @public('public API: Bearer token, checked by public_api')
    def pub_vm_metrics(cluster_id, vm_uuid):
        require('vm.view')
        c = one_cluster(cluster_id, 'vm.view')
        if not _VM.match(vm_uuid):
            raise Problem(404)
        now = _now()
        to = parse_iso(request.args['to'], 'to') if request.args.get('to') else now
        frm = parse_iso(request.args['from'], 'from') if request.args.get('from') else to - timedelta(hours=24)
        if frm >= to:
            raise Problem(400, 'from must be before to')
        if to - frm > timedelta(days=31):
            raise Problem(400, 'at most 31 days per call')
        fields = enum_filter('fields', tuple(_METRIC_FIELDS)) or list(_METRIC_FIELDS)
        try:
            step = int(request.args.get('step') or 300)
        except ValueError:
            raise Problem(400, 'step: a whole number of seconds')
        span = (to - frm).total_seconds()
        step = max(60, step, int(math.ceil(span / 2000 / 60) * 60))
        series = {}
        for f in fields:
            meas, field, scale = _METRIC_FIELDS[f]
            agg = 'sum' if meas == 'vsd_metrics' else 'mean'
            flux = f'''
            from(bucket: "{h.influx_bucket}")
              |> range(start: {iso(frm)}, stop: {iso(to)})
              |> filter(fn: (r) => r["_measurement"] == "{meas}" and r["_field"] == "{field}")
              |> filter(fn: (r) => r["cluster_id"] == "{c.cluster_id}" and r["vm_uuid"] == "{vm_uuid}")
              |> aggregateWindow(every: {step}s, fn: mean, createEmpty: false)
              |> group(columns: ["_time"])
              |> {agg}()
              |> group()
              |> sort(columns: ["_time"])
            '''
            pts = []
            for when, values in h.influx(flux):
                v = values.get('_value')
                if v is not None:
                    pts.append([iso(when), round(float(v) * scale, 4)])
            series[f] = pts
        return _json({'cluster_id': c.cluster_id, 'vm_uuid': vm_uuid, 'from': iso(frm), 'to': iso(to), 'step': step,
                      'series': series})

    # ── 3.7 alerts ─────────────────────────────────────────────────────────────────────────────────
    def alert_list(cl: list, include_muted: bool) -> list[dict]:
        cids = [c.cluster_id for c in cl]
        out = []
        for cid, v in (h.alert_items(cids) if cids else {}).items():
            for it in v.get('items') or []:
                if it.get('muted_until') and not include_muted:
                    continue
                out.append(public_alert(cid, it))
        order = {'critical': 0, 'warning': 1, 'notice': 2, 'info': 3}
        out.sort(key=lambda a: (order.get(a['severity'], 9), a['since'] or '', a['alert_id']))
        return out

    @app.route(BASE + '/alerts')
    @public('public API: Bearer token, checked by public_api')
    def pub_alerts():
        require('cluster.view')
        sev = enum_filter('severity', ('critical', 'warning', 'notice', 'info'))
        rows = alert_list(filtered('cluster.view'), bool_arg('include_muted', False))
        if sev:
            rows = [r for r in rows if r['severity'] in sev]
        return _json(page(rows))

    # ── 3.8 backup status ──────────────────────────────────────────────────────────────────────────
    @app.route(BASE + '/backups/status')
    @public('public API: Bearer token, checked by public_api')
    def pub_backup_status():
        require('backup.view')
        cl = filtered('backup.view')
        vms = vm_data([c.cluster_id for c in cl])
        prot, ok = protection(vms)
        if not ok:
            raise Problem(503, 'the backup service is unavailable')
        rows = []
        for v in vms:
            p = prot.get((v['cluster_id'], v['vm_uuid']))
            if not p:
                continue
            rows.append(backup_row(p))
        want_p, want_l = bool_arg('protected'), bool_arg('late')
        if want_p is not None:
            rows = [r for r in rows if r['protected'] == want_p]
        if want_l is not None:
            rows = [r for r in rows if r['late'] == want_l]
        rows.sort(key=lambda r: (r['cluster_id'], (r['vm_name'] or '').lower(), r['vm_uuid']))
        return _json(page(rows, unavailable=[]))

    # ── 3.9 backup runs ────────────────────────────────────────────────────────────────────────────
    @app.route(BASE + '/backups/runs')
    @public('public API: Bearer token, checked by public_api')
    def pub_backup_runs():
        require('backup.view')
        cids = [c.cluster_id for c in filtered('backup.view')]
        vms = multi('vm')
        status = enum_filter('status', ('COMPLETE', 'ERROR', 'SKIPPED'))
        cur = decode_cursor(request.args.get('since') or request.args.get('cursor'))
        n = limit_arg()
        where = ["s.cluster_id = ANY(%s::uuid[])", "r.status <> 'RUNNING'", 'r.finished_at IS NOT NULL',
                 "r.finished_at < NOW() - make_interval(secs => %s)"]
        params: list = [cids, EVENT_READ_GUARD_SECONDS]
        if cur:
            try:
                t, rid = parse_iso(cur['t'], 'cursor'), int(cur['id'])
            except (KeyError, TypeError, ValueError):
                raise Problem(400, 'cursor: not a cursor this API returned')
            where.append('(r.finished_at, r.id) > (%s, %s)')
            params += [t, rid]
        else:
            where.append("r.finished_at > NOW() - INTERVAL '48 hours'")
        if vms:
            where.append('s.vm_uuid = ANY(%s)'); params.append(vms)
        if status:
            where.append('r.status = ANY(%s)'); params.append(status)
        rows = []
        if cids:
            with h.pg() as conn, conn.cursor() as c:
                c.execute(f'''SELECT r.id, s.cluster_id::text AS cluster_id, s.vm_uuid, s.vm_name, r.policy_id, r.mode,
                                     r.point_kind, r.status, r.message, r.started_at, r.finished_at, r.bytes_written
                                FROM backup.runs r JOIN backup.plans s ON s.id = r.schedule_id
                               WHERE {' AND '.join(where)} ORDER BY r.finished_at, r.id LIMIT %s''', params + [n])
                rows = [dict(r) for r in c.fetchall()]
        items = [{'run_id': r['id'], 'cluster_id': r['cluster_id'], 'vm_uuid': r['vm_uuid'], 'vm_name': r['vm_name'],
                  'policy_id': r['policy_id'], 'mode': r['mode'], 'point_kind': r['point_kind'], 'status': r['status'],
                  'message': _clean_message(r['message']), 'started_at': iso(r['started_at']),
                  'finished_at': iso(r['finished_at']),
                  'duration_seconds': int((r['finished_at'] - r['started_at']).total_seconds())
                  if r['started_at'] and r['finished_at'] else None,
                  'bytes_written': r['bytes_written']} for r in rows]
        nxt = encode_cursor({'t': iso_full(rows[-1]['finished_at']), 'id': rows[-1]['id']}) if rows else \
            (request.args.get('since') or request.args.get('cursor'))
        return _json({'items': items, 'next_cursor': nxt, 'as_of': iso(_now())})

    # ── 3.10 / 3.11 vulnerabilities ────────────────────────────────────────────────────────────────
    @app.route(BASE + '/vulnerabilities/summary')
    @public('public API: Bearer token, checked by public_api')
    def pub_vuln_summary():
        require('vuln.view')
        rows, ok = vuln_rows([c.cluster_id for c in filtered('vuln.view')])
        if not ok:
            raise Problem(503, 'the backup service (vulnerabilities) is unavailable')
        kev = bool_arg('kev')
        if kev is not None:
            rows = [r for r in rows if bool(r.get('open') and r['open'].get('known_exploited')) == kev]
        rows.sort(key=lambda r: (-((r.get('open') or {}).get('known_exploited') or 0),
                                 -((r.get('open') or {}).get('critical') or 0), (r.get('vm_name') or '').lower()))
        return _json(page(rows))

    @app.route(BASE + '/vulnerabilities/findings')
    @public('public API: Bearer token, checked by public_api')
    def pub_findings():
        require('vuln.view')
        cids = [c.cluster_id for c in filtered('vuln.view')]
        cur = decode_cursor(request.args.get('since') or request.args.get('cursor'))
        body = {'clusters': cids, 'vms': multi('vm'),
                'severity': enum_filter('severity', ('critical', 'high', 'medium', 'low', 'negligible', 'unknown')),
                'kev': bool_arg('kev'), 'state': (enum_filter('state', ('open', 'fixed')) or ['open']),
                'after': (cur or {}).get('seq'), 'limit': limit_arg(500, 1000), 'guard_seconds': EVENT_READ_GUARD_SECONDS}
        if not cids:
            return _json({'items': [], 'next_cursor': request.args.get('since'), 'as_of': iso(_now())})
        status, data = h.backup_call('POST', 'public/findings', body)
        if status != 200 or not isinstance(data, dict):
            raise Problem(503, 'the backup service (vulnerabilities) is unavailable')
        items = data.get('findings') or []
        last = data.get('last_seq')
        nxt = encode_cursor({'seq': last}) if last is not None else (request.args.get('since') or request.args.get('cursor'))
        return _json({'items': items, 'next_cursor': nxt, 'as_of': iso(_now())})

    # ── 3.12 capacity ──────────────────────────────────────────────────────────────────────────────
    _SENT = {'INFO': 'info', 'WARNING': 'warning', 'CRITICAL': 'critical', 'EMERGENCY': 'critical'}

    def capacity_rows(cids: list[str]) -> list[dict]:
        if not cids:
            return []
        with h.pg() as conn, conn.cursor() as cur:
            cur.execute('''SELECT DISTINCT ON (cluster_id, node_uuid, resource_dimension)
                                  cluster_id::text AS cluster_id, node_uuid::text AS node_uuid,
                                  resource_dimension::text AS resource, days_until_exhaustion, exhaustion_date,
                                  current_usage_pct, growth_rate_per_day, severity::text AS severity, calculated_at
                             FROM recommendations.resource_exhaustion
                            WHERE cluster_id = ANY(%s::uuid[]) AND expires_at > NOW()
                            ORDER BY cluster_id, node_uuid, resource_dimension, calculated_at DESC''', (cids,))
            rows = [dict(r) for r in cur.fetchall()]
        return [{'cluster_id': r['cluster_id'], 'node_uuid': r['node_uuid'], 'resource': r['resource'],
                 'days_until_exhaustion': r['days_until_exhaustion'], 'exhaustion_date': iso(r['exhaustion_date']),
                 'current_usage_ratio': _pct(r['current_usage_pct']), 'growth_per_day_ratio': _pct(r['growth_rate_per_day']),
                 'severity': _SENT.get(r['severity'], 'info'), 'calculated_at': iso(r['calculated_at'])} for r in rows]

    @app.route(BASE + '/capacity')
    @public('public API: Bearer token, checked by public_api')
    def pub_capacity():
        require('cluster.view')
        res = enum_filter('resource', ('cpu', 'ram', 'storage_capacity', 'storage_latency', 'network'))
        sev = enum_filter('severity', ('critical', 'warning', 'info'))
        rows = capacity_rows([c.cluster_id for c in filtered('cluster.view')])
        rows = [r for r in rows if (not res or r['resource'] in res) and (not sev or r['severity'] in sev)]
        rows.sort(key=lambda r: (r['days_until_exhaustion'] if r['days_until_exhaustion'] is not None else 10 ** 9,
                                 r['cluster_id'], r['resource']))
        return _json(page(rows))

    # ── 3.15 replication ───────────────────────────────────────────────────────────────────────────
    def replication_rows(cl: list, visible: list | None = None) -> list[dict]:
        """`visible`: the clusters the reader may see. target_cluster_id names only one of those, so a DR cluster
        outside the client's place stays unknown to it (security review); without `visible` it is always null."""
        cids = [c.cluster_id for c in cl]
        recs = latest('replication_metrics', ('percent_complete', 'block_count_diff', 'block_count_sent', 'label',
                                              'last_replicated', 'last_movement', 'stalled'), cids)
        rep = public_data.newest(recs, lambda v: (v.get('cluster_id'), v.get('replication_uuid')))
        names = {}
        for v in vm_data(cids) if cids else []:
            names[(v['cluster_id'], v['vm_uuid'])] = v['name']
        by_hc = {c.hc_cluster_uuid: c.cluster_id for c in (visible or []) if c.hc_cluster_uuid}
        out = []
        for (cid, ruuid), r in rep.items():
            t = r['tags']
            vm = t.get('source_vm_uuid')
            enabled = str(t.get('enabled')).lower() == 'true'
            diff, sent = _int(r.get('block_count_diff')), _int(r.get('block_count_sent'))
            out.append({
                'cluster_id': cid, 'vm_uuid': vm, 'vm_name': names.get((cid, vm)),
                'replication_uuid': ruuid, 'enabled': enabled, 'label': r.get('label') or None,
                'target_vm_uuid': t.get('target_vm_uuid') or None,
                'target_cluster_id': by_hc.get(t.get('target_cluster_uuid')) if t.get('target_cluster_uuid') else None,
                'in_progress': bool(diff and sent is not None and sent < diff),
                'percent_complete': _int(r.get('percent_complete')),
                'blocks_remaining': max(0, diff - sent) if diff is not None and sent is not None else None,
                'last_replicated': iso(_epoch(r.get('last_replicated'))),
                'last_movement': iso(_epoch(r.get('last_movement'))),
                'stalled': bool(enabled and r.get('stalled')),
            })
        out.sort(key=lambda x: (x['cluster_id'], (x['vm_name'] or '').lower(), x['replication_uuid']))
        return out

    @app.route(BASE + '/replication')
    @public('public API: Bearer token, checked by public_api')
    def pub_replication():
        require('cluster.view')
        rows = replication_rows(filtered('cluster.view'), visible=clusters_for('cluster.view'))
        vms = multi('vm')
        stalled = bool_arg('stalled')
        if vms:
            rows = [r for r in rows if r['vm_uuid'] in vms]
        if stalled is not None:
            rows = [r for r in rows if r['stalled'] == stalled]
        return _json(page(rows))

    # ── 3.13 events ────────────────────────────────────────────────────────────────────────────────
    @app.route(BASE + '/events')
    @public('public API: Bearer token, checked by public_api')
    def pub_events():
        a = acc()
        c = g.pub_client
        types = multi('type')
        sev = enum_filter('severity', ('critical', 'warning', 'notice', 'info'))
        raw = request.args.get('since') or request.args.get('cursor')
        n = limit_arg(500, 1000)
        where, params = ['e.created_at < NOW() - make_interval(secs => %s)'], [EVENT_READ_GUARD_SECONDS]
        gap = False
        if raw == 'start':
            pass
        elif raw:
            cur = decode_cursor(raw)
            try:
                after = int(cur['id'])
            except (KeyError, TypeError, ValueError):
                raise Problem(400, 'since: not a cursor this API returned')
            where.append('e.id > %s'); params.append(after)
            with h.pg() as conn, conn.cursor() as cc:
                cc.execute("SELECT MIN(id) AS lo FROM events.log")
                lo = cc.fetchone()['lo']
            gap = lo is not None and after + 1 < lo
        else:
            where.append("e.created_at > NOW() - make_interval(hours => %s)"); params.append(EVENT_DEFAULT_HOURS)
        # scope: the clusters the client reads; events without a cluster (access.*) only for clients on the whole
        # install whose role reads clusters (a backup-only role is not an installation-wide monitor)
        cids = [x.cluster_id for x in clusters_for('cluster.view')] if a.held_anywhere('cluster.view') else []
        root = c['scope_kind'] == 'root' and a.held_anywhere('cluster.view')
        where.append('(e.cluster_id = ANY(%s::uuid[])' + (' OR e.cluster_id IS NULL)' if root else ')'))
        params.append(cids)
        if not a.held_anywhere('vuln.view'):
            where.append("e.type NOT LIKE 'vuln.%%'")
        if not a.held_anywhere('backup.view'):
            where.append("e.type NOT LIKE 'backup.%%'")
        if c.get('vuln_events_from') != 'high':
            where.append("e.type <> 'vuln.high_open'")
        if types:
            ors = []
            for t in types:
                if not re.fullmatch(r'[a-z_]+(\.[a-z_]+)?\*?|[a-z_]+\.\*', t):
                    raise Problem(400, f'type: {t[:40]!r} is not an event type or prefix')
                if t.endswith('*'):
                    ors.append('e.type LIKE %s'); params.append(t[:-1].rstrip('.') + '.%' if t.endswith('.*') else t[:-1] + '%')
                else:
                    ors.append('e.type = %s'); params.append(t)
            where.append('(' + ' OR '.join(ors) + ')')
        if sev:
            where.append('e.severity = ANY(%s)'); params.append(sev)
        with h.pg() as conn, conn.cursor() as cc:
            cc.execute(f'''SELECT e.* , e.cluster_id::text AS cluster_id, e.folder_id::text AS folder_id
                             FROM events.log e WHERE {' AND '.join(where)} ORDER BY e.id LIMIT %s''', params + [n])
            rows = [dict(r) for r in cc.fetchall()]
            if not rows and not raw:
                # no cursor and nothing in 48 hours: a cursor that starts from now
                cc.execute('SELECT COALESCE(MAX(id), 0) AS hi FROM events.log WHERE created_at < NOW() - make_interval(secs => %s)',
                           (EVENT_READ_GUARD_SECONDS,))
                hi = cc.fetchone()['hi']
            else:
                hi = None
        base = h.link_base()
        items = [public_event(r, base) for r in rows]
        if rows:
            nxt = encode_cursor({'id': rows[-1]['id']})
        elif raw and raw != 'start':
            nxt = raw
        else:
            nxt = encode_cursor({'id': hi or 0})
        out = {'items': items, 'next_cursor': nxt}
        if gap:
            out['gap'] = True
        return _json(out)

    # ── 3.14 Prometheus ────────────────────────────────────────────────────────────────────────────
    metrics_cache: dict[str, tuple[float, str]] = {}
    metrics_locks: dict[str, threading.Lock] = {}
    metrics_guard = threading.Lock()

    @app.route(BASE + '/metrics')
    @public('public API: Bearer token, checked by public_api')
    def pub_metrics():
        """One build at a time per client, and the answer reused for METRICS_CACHE_SECONDS: a scrape that comes in
        while one is being built waits for it and gets the same answer. Without this, scrapes that outlast
        Prometheus' timeout pile up on HCM (seen on 1.13.0: one every minute, each 50+ s)."""
        key = g.pub_client['client_id']
        with metrics_guard:
            lock = metrics_locks.setdefault(key, threading.Lock())
            if len(metrics_cache) > 1000:
                metrics_cache.clear()
        with lock:
            hit = metrics_cache.get(key)
            if hit and time.monotonic() - hit[0] < METRICS_CACHE_SECONDS:
                body = hit[1]
            else:
                body = build_metrics()
                metrics_cache[key] = (time.monotonic(), body)
        return Response(body, mimetype='text/plain; version=0.0.4; charset=utf-8')

    def build_metrics() -> str:
        started = time.monotonic()
        a = acc()
        lines: list[str] = []
        cl = filtered('cluster.view') if a.held_anywhere('cluster.view') else []
        names = {c.cluster_id: c.name for c in cl}
        tree = a.tree

        def lab(cid, **kw):
            d = {'cluster': names.get(cid, cid), 'cluster_id': cid}
            d.update({k: v for k, v in kw.items() if v is not None})
            return d

        m = MetricWriter(lines)
        if cl:
            cids = [c.cluster_id for c in cl]
            rows = cluster_rows(cl)
            nodes, _ = node_data(cids)
            m.family('hcm_cluster_up', 'gauge', '1 if HCM has data from the cluster of the last 5 minutes.')
            for r in rows:
                fid = folder_of(r['cluster_id'])
                m.sample('hcm_cluster_up', 0 if r['state'] == 'unreachable' else 1,
                         lab(r['cluster_id'], folder=tree.name.get(fid) if fid else None))
            m.family('hcm_node_up', 'gauge', '1 if the node is online.')
            for cid, ns in nodes.items():
                for n in ns:
                    m.sample('hcm_node_up', 1 if n['online'] else 0, lab(cid, node=n['lan_ip'] or n['node_uuid'], node_uuid=n['node_uuid']))
            m.family('hcm_alerts_open', 'gauge', 'Open alerts (muted ones left out), per severity.')
            for r in rows:
                for s, v in r['alerts_open'].items():
                    m.sample('hcm_alerts_open', v, lab(r['cluster_id'], severity=s))
            for fam, key, helptext in (('hcm_cluster_storage_used_bytes', 'storage_bytes_used', 'Used storage.'),
                                       ('hcm_cluster_storage_total_bytes', 'storage_bytes_total', 'Storage capacity.')):
                m.family(fam, 'gauge', helptext)
                for r in rows:
                    if r['capacity'][key] is not None:
                        m.sample(fam, r['capacity'][key], lab(r['cluster_id']))
            if a.held_anywhere('vm.view'):
                vrows, _ = vm_rows_full([c for c in cl if 'vm.view' in a.cluster_perms(c.cluster_id)])
                fams = (('hcm_vm_running', 'gauge', '1 if the VM runs.', lambda v: 1 if v['state'] == 'running' else 0),
                        ('hcm_vm_cpu_ratio', 'gauge', 'CPU use of the VM, 0-1.', lambda v: v['current']['cpu_ratio']),
                        ('hcm_vm_read_iops', 'gauge', 'Read IOPS over the VM\'s disks.', lambda v: v['current']['read_iops']),
                        ('hcm_vm_write_iops', 'gauge', 'Write IOPS over the VM\'s disks.', lambda v: v['current']['write_iops']),
                        ('hcm_vm_memory_bytes', 'gauge', 'Memory given to the VM.', lambda v: v['memory_bytes']),
                        ('hcm_vm_vcpus', 'gauge', 'vCPUs of the VM.', lambda v: v['vcpu']),
                        ('hcm_vm_disk_bytes', 'gauge', 'Disk capacity of the VM.',
                         lambda v: _sum(d['capacity_bytes'] for d in v['disks']) if v['disks'] else None))
                for fam, typ, helptext, get in fams:
                    m.family(fam, typ, helptext)
                    for v in vrows:
                        val = get(v)
                        if val is not None:
                            m.sample(fam, val, lab(v['cluster_id'], vm=v['name'], vm_uuid=v['vm_uuid']))
                if a.held_anywhere('backup.view'):
                    bc = [c.cluster_id for c in cl if 'backup.view' in a.cluster_perms(c.cluster_id)]
                    prot, ok = protection([v for v in vrows if v['cluster_id'] in bc])
                    m.family('hcm_vm_protected', 'gauge', '1 if the VM has an enabled backup plan.')
                    m.family('hcm_backup_last_success_timestamp_seconds', 'gauge', 'Unix time of the last successful backup.')
                    m.family('hcm_backup_late', 'gauge', '1 if the VM\'s backup is late (2 hours past its expected finish).')
                    for (cid, uuid), p in prot.items():
                        l = lab(cid, vm=p.get('vm_name'), vm_uuid=uuid)
                        m.sample('hcm_vm_protected', 1 if p.get('protected') else 0, l)
                        if p.get('last_success'):
                            m.sample('hcm_backup_last_success_timestamp_seconds', _unix(p['last_success']), l)
                        if p.get('protected'):
                            m.sample('hcm_backup_late', 1 if p.get('late') else 0, l)
                if a.held_anywhere('vuln.view'):
                    vc = [c.cluster_id for c in cl if 'vuln.view' in a.cluster_perms(c.cluster_id)]
                    vr, _ = vuln_rows(vc)
                    m.family('hcm_vuln_findings_open', 'gauge', 'Open vulnerability findings (muted ones left out), per severity.')
                    m.family('hcm_vuln_known_exploited_open', 'gauge', 'Open findings that are known to be exploited (CISA KEV).')
                    m.family('hcm_vm_end_of_support', 'gauge', '1 if an operating system of the VM is out of support.')
                    for r in vr:
                        l = lab(r['cluster_id'], vm=r.get('vm_name'), vm_uuid=r['vm_uuid'])
                        o = r.get('open')
                        if o:
                            for s in ('critical', 'high', 'medium', 'low'):
                                m.sample('hcm_vuln_findings_open', o.get(s) or 0, dict(l, severity=s))
                            m.sample('hcm_vuln_known_exploited_open', o.get('known_exploited') or 0, l)
                        if r.get('systems') is not None:
                            m.sample('hcm_vm_end_of_support', 1 if any(s.get('out_of_support') for s in r['systems']) else 0, l)
            m.family('hcm_capacity_exhaustion_days', 'gauge', 'Days until Foresight expects the resource to run out.')
            for r in capacity_rows(cids):
                if r['days_until_exhaustion'] is not None:
                    m.sample('hcm_capacity_exhaustion_days', r['days_until_exhaustion'],
                             lab(r['cluster_id'], node_uuid=r['node_uuid'], resource=r['resource']))
            reps = replication_rows(cl)
            m.family('hcm_replication_enabled', 'gauge', '1 if HyperCore replication of the VM is on.')
            m.family('hcm_replication_stalled', 'gauge', '1 if replication did not move for 60 minutes.')
            m.family('hcm_replication_last_timestamp_seconds', 'gauge', 'Unix time of the newest replicated snapshot.')
            for r in reps:
                l = lab(r['cluster_id'], vm=r['vm_name'], vm_uuid=r['vm_uuid'])
                m.sample('hcm_replication_enabled', 1 if r['enabled'] else 0, l)
                m.sample('hcm_replication_stalled', 1 if r['stalled'] else 0, l)
                if r['last_replicated']:
                    m.sample('hcm_replication_last_timestamp_seconds', _unix(r['last_replicated']), l)
        m.family('hcm_scrape_duration_seconds', 'gauge', 'How long HCM took to answer this scrape.')
        m.sample('hcm_scrape_duration_seconds', round(time.monotonic() - started, 3), {})
        m.render()
        return '\n'.join(lines) + '\n'

    # ── the spec ───────────────────────────────────────────────────────────────────────────────────
    @app.route(BASE + '/openapi.json')
    @public('the public API specification: contains no data, readable without a token')
    def pub_openapi():
        try:
            with open(SPEC_PATH, 'rb') as f:
                body = f.read()
        except OSError:
            raise Problem(404)
        return Response(body, mimetype='application/json')

    # ── catch-all: unknown paths under the API answer problem+json, not the dashboard's 404 page ────
    @app.route(BASE + '/<path:rest>')
    @public('public API: unknown path')
    def pub_unknown(rest):
        raise Problem(404)

    # for the event pass (event_sources): the same data the endpoints read, without a request
    return SimpleNamespace(public_alert=public_alert, node_data=node_data, replication_rows=replication_rows,
                           metrics_cache=metrics_cache)


# ── shaping, pure ─────────────────────────────────────────────────────────────────────────────────────
_ALERT_SOURCE = {'condition': 'hypercore', 'notice': 'backup', 'console': 'hcm'}


def public_alert(cid: str, it: dict) -> dict:
    kind = it.get('kind') or 'condition'
    code = it.get('name') if kind == 'condition' else (it.get('notice_kind') if kind == 'notice' else 'console_open')
    return {
        'alert_id': f"{cid}:{it.get('key')}",
        'cluster_id': cid,
        'source': _ALERT_SOURCE.get(kind, 'hcm'),
        'kind': kind,
        'code': code,
        'severity': it.get('severity'),
        'title': it.get('description') or code,
        'node_uuid': it.get('node_uuid') or None,
        'vm_uuid': it.get('vm_uuid') or None,
        'since': it.get('since'),
        'muted_until': it.get('muted_until'),
    }


def backup_row(p: dict) -> dict:
    return {'cluster_id': p['cluster_id'], 'vm_uuid': p['vm_uuid'], 'vm_name': p.get('vm_name'),
            'protected': p['protected'], 'reason': p.get('reason'), 'policy': p.get('policy'),
            'last_success': _z(p.get('last_success')), 'last_failure': _z(p.get('last_failure')),
            'last_status': p.get('last_status'), 'expected_by': _z(p.get('expected_by')), 'late': p['late'],
            'restore_points': p.get('restore_points', 0), 'last_verified': _z(p.get('last_verified')),
            'last_test_restore': (dict(p['last_test_restore'], at=_z(p['last_test_restore'].get('at')))
                                  if p.get('last_test_restore') else None)}


def public_event(r: dict, base: str | None) -> dict:
    data = r.get('data')
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            data = None
    link = r.get('link')
    return {
        'event_id': f"evt_{r['id']:016x}",
        'time': iso(r['at']),
        'type': r['type'], 'state': r['state'], 'severity': r['severity'], 'dedup_key': r.get('dedup_key'),
        'cluster_id': r.get('cluster_id'), 'folder_id': r.get('folder_id'), 'vm_uuid': r.get('vm_uuid'),
        'node_uuid': r.get('node_uuid'), 'title': r['title'], 'detail': r.get('detail'),
        'link': (base.rstrip('/') + '/' + link.lstrip('/')) if (base and link) else None,
        'data': data or {},
    }


def iso_full(v: datetime) -> str:
    """A time with microseconds, for a keyset cursor (iso() drops them)."""
    return v.astimezone(timezone.utc).isoformat()


def _z(v):
    """A time the backup service sent (isoformat with offset) in the API's Z form."""
    if not v:
        return None
    try:
        return iso(datetime.fromisoformat(str(v).replace('Z', '+00:00')))
    except ValueError:
        return v


def _sum(values):
    vals = [v for v in values if v is not None]
    return sum(vals) if vals else None


def _int(v):
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _epoch(v):
    try:
        return datetime.fromtimestamp(float(v), timezone.utc) if v else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _unix(v):
    """Unix seconds of an ISO time another service sent; None (no sample) when it is not one."""
    try:
        return int(datetime.fromisoformat(str(v).replace('Z', '+00:00')).timestamp())
    except (TypeError, ValueError):
        return None


def _pct(v):
    return round(float(v) / 100.0, 4) if v is not None else None


_SECRETS = re.compile(r'(?i)(smb|cifs)://[^\s@/]+@')     # user:pass@ or user@ (a user name alone says too much)


def _clean_message(msg: str | None) -> str:
    """A run message, with credentials in a share URL taken out (smb://user[:pass]@host -> smb://***@host)."""
    if not msg:
        return ''
    return _SECRETS.sub(lambda m: m.group(1) + '://***@', msg)[:1000]


class MetricWriter:
    """Prometheus text format (0.0.4). Samples are kept per family and written after its HELP and TYPE lines, so
    families may be filled in any order (the format wants each family's samples together)."""
    _NAME = re.compile(r'^[a-zA-Z_:][a-zA-Z0-9_:]*$')

    def __init__(self, lines: list[str]):
        self.lines = lines
        self.families: dict[str, tuple[str, str, list[str]]] = {}

    def family(self, name: str, typ: str, helptext: str) -> None:
        assert self._NAME.match(name)
        self.families.setdefault(name, (typ, helptext, []))

    def sample(self, name: str, value, labels: dict) -> None:
        if value is None:
            return
        if isinstance(value, bool):
            value = int(value)
        lab = ','.join(f'{k}="{_esc(v)}"' for k, v in labels.items() if v is not None)
        self.families[name][2].append(f'{name}{{{lab}}} {value}' if lab else f'{name} {value}')

    def render(self) -> None:
        for name, (typ, helptext, samples) in self.families.items():
            self.lines.append(f'# HELP {name} {helptext}')
            self.lines.append(f'# TYPE {name} {typ}')
            self.lines.extend(samples)


def _esc(v) -> str:
    return str(v).replace('\\', '\\\\').replace('\n', '\\n').replace('"', '\\"')
