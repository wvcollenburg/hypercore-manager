"""
push_format.py — what a push target receives (plans/PLAN-public-api.md P4). Pure: no network, no database.

Webhook
    POST <url>, Content-Type application/json, the body is one event exactly as GET /events returns it.
    Headers:
      X-HCM-Event-Id:   evt_…            (the same id on a retry: deduplicate on it)
      X-HCM-Timestamp:  unix seconds of this attempt
      X-HCM-Signature:  sha256=<hex HMAC-SHA256 over "<timestamp>.<body>" with the target's secret>
    The receiver recomputes the HMAC and refuses a timestamp more than five minutes off (replay).
    Any 2xx is delivered; anything else, or no answer within 10 seconds, is retried.

Syslog (RFC 5424 over TCP, RFC 5425 TLS; RFC 6587 octet counting)
    <PRI>1 TIMESTAMP HOSTNAME hcm - MSGID - MSG
      PRI      facility local0 (16) * 8 + severity (critical 2, warning 4, notice 5, info 6)
      MSGID    the event type (backup.failed)
      MSG      the event as JSON (format json) or as a CEF record (format cef)
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

SYSLOG_FACILITY = 16                         # local0
_SYSLOG_SEVERITY = {'critical': 2, 'warning': 4, 'notice': 5, 'info': 6}
_CEF_SEVERITY = {'critical': 10, 'warning': 7, 'notice': 4, 'info': 2}
SEVERITIES = ('critical', 'warning', 'notice', 'info')
_TYPE = re.compile(r'^[a-z_]+(\.[a-z_]+)?$|^[a-z_]+\.\*$')
_HOST = re.compile(r'^[A-Za-z0-9.-]{1,253}$')


# ── validation of what an admin enters ────────────────────────────────────────────────────────────────
def webhook_url(v) -> str:
    """An http(s) URL without credentials in it."""
    url = str(v or '').strip()
    parts = urlsplit(url)
    if parts.scheme not in ('https', 'http') or not parts.hostname or len(url) > 2000:
        raise ValueError('a webhook needs an http:// or https:// address')
    if parts.username or parts.password:
        raise ValueError('put no user name or password in the address: the signature proves it is HCM')
    if any(c in url for c in ' \r\n\t'):
        raise ValueError('the address contains spaces or line breaks')
    return url


def syslog_host(v) -> str:
    host = str(v or '').strip()
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    if not _HOST.match(host) or host.startswith(('-', '.')):
        raise ValueError('a syslog server is a host name or an IP address')
    return host


def port(v, default: int) -> int:
    try:
        n = int(v if v not in (None, '') else default)
    except (TypeError, ValueError):
        raise ValueError('the port is a number from 1 to 65535')
    if not 1 <= n <= 65535:
        raise ValueError('the port is a number from 1 to 65535')
    return n


def types(v) -> list[str]:
    """Event types or prefixes (backup.*); empty means every type."""
    raw = v if isinstance(v, list) else str(v or '').replace(',', ' ').split()
    out = []
    for t in raw:
        t = str(t).strip()
        if not t:
            continue
        if not _TYPE.match(t):
            raise ValueError(f'{t[:40]!r} is not an event type such as backup.failed, or a prefix such as backup.*')
        if t not in out:
            out.append(t)
    if len(out) > 40:
        raise ValueError('at most 40 event types')
    return out


def type_matches(event_type: str, wanted: list[str]) -> bool:
    if not wanted:
        return True
    for t in wanted:
        if t.endswith('.*') and event_type.startswith(t[:-1]):
            return True
        if event_type == t:
            return True
    return False


def severity_ok(severity: str, minimum: str) -> bool:
    order = {s: i for i, s in enumerate(SEVERITIES)}
    return order.get(severity, 3) <= order.get(minimum, 3)


# ── webhook ───────────────────────────────────────────────────────────────────────────────────────────
def webhook_request(event: dict, secret: str, now: int) -> tuple[bytes, dict]:
    """(body, headers) of one webhook call."""
    body = json.dumps(event, separators=(',', ':'), ensure_ascii=False).encode()
    ts = str(int(now))
    sig = hmac.new(secret.encode(), ts.encode() + b'.' + body, hashlib.sha256).hexdigest()
    return body, {'Content-Type': 'application/json', 'User-Agent': 'HyperCore-Manager',
                  'X-HCM-Event-Id': event['event_id'], 'X-HCM-Timestamp': ts, 'X-HCM-Signature': f'sha256={sig}'}


def verify_signature(body: bytes, headers: dict, secret: str, now: int, tolerance: int = 300) -> bool:
    """What a receiver does (also the manual's example, and the tests' check)."""
    try:
        ts = int(headers['X-HCM-Timestamp'])
    except (KeyError, ValueError):
        return False
    if abs(now - ts) > tolerance:
        return False
    want = 'sha256=' + hmac.new(secret.encode(), str(ts).encode() + b'.' + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, headers.get('X-HCM-Signature', ''))


# ── syslog ────────────────────────────────────────────────────────────────────────────────────────────
def _cef_header(v) -> str:
    return str(v if v is not None else '').replace('\\', '\\\\').replace('|', '\\|').replace('\r', ' ').replace('\n', ' ')


def _cef_ext(v) -> str:
    return (str(v).replace('\\', '\\\\').replace('=', '\\=').replace('\r', '\\r').replace('\n', '\\n'))


def cef(event: dict, version: str) -> str:
    """A CEF:0 record of an event (ArcSight, Microsoft Sentinel's CEF connector, QRadar)."""
    ext = []

    def add(k, v):
        if v not in (None, ''):
            ext.append(f'{k}={_cef_ext(v)}')
    try:
        rt = int(datetime.fromisoformat(event['time'].replace('Z', '+00:00')).timestamp() * 1000)
    except (KeyError, TypeError, ValueError, AttributeError):
        rt = None
    add('rt', rt)
    add('externalId', event.get('event_id'))
    add('cs1Label', 'dedupKey')
    add('cs1', event.get('dedup_key'))
    add('cs2Label', 'state')
    add('cs2', event.get('state'))
    add('cs3Label', 'clusterId')
    add('cs3', event.get('cluster_id'))
    add('cs4Label', 'vmUuid')
    add('cs4', event.get('vm_uuid'))
    add('cs5Label', 'nodeUuid')
    add('cs5', event.get('node_uuid'))
    add('cs6Label', 'folderId')
    add('cs6', event.get('folder_id'))
    add('msg', event.get('detail'))
    add('request', event.get('link'))
    if event.get('data'):
        add('flexString1Label', 'data')
        add('flexString1', json.dumps(event['data'], separators=(',', ':'), ensure_ascii=False)[:1000])
    sev = _CEF_SEVERITY.get(event.get('severity'), 5)
    head = '|'.join(['CEF:0', 'HyperCore Manager', 'HCM', _cef_header(version or '-'), _cef_header(event.get('type')),
                     _cef_header(event.get('title')), str(sev)])
    return head + '|' + ' '.join(ext)


def syslog_frame(event: dict, fmt: str, hostname: str, version: str) -> bytes:
    """One RFC 5424 message, octet-counted for TCP (RFC 6587)."""
    pri = SYSLOG_FACILITY * 8 + _SYSLOG_SEVERITY.get(event.get('severity'), 6)
    ts = event.get('time') or datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    host = re.sub(r'[^\x21-\x7e]', '', hostname or '')[:255] or '-'
    msgid = re.sub(r'[^\x21-\x7e]', '', event.get('type') or '')[:32] or '-'
    msg = cef(event, version) if fmt == 'cef' else json.dumps(event, separators=(',', ':'), ensure_ascii=False)
    line = f'<{pri}>1 {ts} {host} hcm - {msgid} - {msg}'.encode()
    return str(len(line)).encode() + b' ' + line


def test_event(target_name: str, now: datetime) -> dict:
    """The message 'Send test' delivers: an event's shape, type hcm.test."""
    return {'event_id': 'evt_test', 'time': now.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'type': 'hcm.test', 'state': 'none', 'severity': 'info', 'dedup_key': None, 'cluster_id': None,
            'folder_id': None, 'vm_uuid': None, 'node_uuid': None,
            'title': f'Test message from HyperCore Manager for {target_name}', 'detail': None, 'link': None, 'data': {}}
