"""
server.py — the scanner service: keeps the vulnerability data fresh and matches inventories against it.

It holds no credentials and has no database access: it sits on a network of its own that only the backup service
joins, downloads public data, and answers

  GET  /health                 liveness
  GET  /status                 every source: data date, last refresh, last error; data_version for re-matching
  POST /refresh {sources?}     refresh now (all sources, or the named ones), in the background
  POST /match   {inventory}    findings for one VM's inventory (see matching.match)
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import matching
import unchecked
import sources
import store as store_mod

VERSION = '1.0.0'
DATA_DIR = os.environ.get('SCANNER_DATA', '/data')
PORT = int(os.environ.get('SCANNER_PORT', '8085'))
CHECK_EVERY = 600                          # seconds between "is a source due?" checks
MAX_BODY = 64 << 20

log = logging.getLogger('scanner')


class Scanner:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.store = store_mod.Store(os.path.join(data_dir, 'scanner.db'))
        self._refreshing = threading.Lock()
        self.current: list[str] = []

    def refresh(self, names: list[str] | None = None) -> dict:
        if not self._refreshing.acquire(blocking=False):
            return {}
        try:
            names = names or sources.due(self.store)
            out = {}
            for n in names:
                self.current = [n]
                if n == 'grype':                      # a match must not read the database while it is replaced
                    with matching._grype_lock:
                        out.update(sources.refresh(self.store, self.data_dir, [n]))
                else:
                    out.update(sources.refresh(self.store, self.data_dir, [n]))
            return out
        finally:
            self.current = []
            self._refreshing.release()

    def refresh_async(self, names: list[str] | None = None) -> bool:
        if self._refreshing.locked():
            return False
        threading.Thread(target=self.refresh, args=(names,), daemon=True, name='refresh').start()
        return True

    def loop(self):
        while True:
            try:
                self.refresh()
            except Exception:                         # noqa: BLE001 — the loop must survive anything
                log.exception('refresh failed')
            time.sleep(CHECK_EVERY)

    def status(self) -> dict:
        st = self.store.sources()
        ok = [s['refreshed'] for s in st.values() if s.get('refreshed')]
        return {'version': VERSION, 'sources': {n: {k: s.get(k) for k in ('refreshed', 'built', 'detail', 'error', 'tried')}
                                                for n, s in st.items()},
                'missing': sorted(set(sources.REFRESH_EVERY) - {n for n, s in st.items() if s.get('refreshed')}),
                'refreshing': list(self.current),
                'data_version': max(ok) if ok else None}


def make_handler(scanner: Scanner):
    class Handler(BaseHTTPRequestHandler):
        server_version = f'hcm-scanner/{VERSION}'
        sys_version = ''

        def log_message(self, fmt, *args):            # access log at debug level only: inventories are not logged
            log.debug('%s %s', self.address_string(), fmt % args)

        def _send(self, code: int, body: dict):
            data = json.dumps(body, default=str).encode()
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> dict | None:
            n = int(self.headers.get('Content-Length') or 0)
            if n <= 0 or n > MAX_BODY:
                return None
            try:
                body = json.loads(self.rfile.read(n))
            except ValueError:
                return None
            return body if isinstance(body, dict) else None

        def do_GET(self):
            if self.path == '/health':
                return self._send(200, {'ok': True, 'version': VERSION})
            if self.path == '/status':
                return self._send(200, scanner.status())
            if self.path == '/unchecked':
                try:
                    entries = [e for e in unchecked.recent(scanner.store, scanner.data_dir) if not e.get('dotnet_checked')]
                    return self._send(200, {'days': unchecked.DAYS, 'entries': entries})
                except Exception as e:                # noqa: BLE001
                    log.exception('unchecked failed')
                    return self._send(500, {'error': f'{type(e).__name__}: {e}'})
            return self._send(404, {'error': 'not found'})

        def do_POST(self):
            if self.path == '/refresh':
                body = self._body() if int(self.headers.get('Content-Length') or 0) else {}
                names = (body or {}).get('sources') or None
                if names and (not isinstance(names, list) or set(names) - set(sources.REFRESH_EVERY)):
                    return self._send(400, {'error': f'sources: one or more of {sorted(sources.REFRESH_EVERY)}'})
                started = scanner.refresh_async(names or list(sources.REFRESH_EVERY))
                return self._send(202 if started else 409, {'started': started})
            if self.path == '/match':
                body = self._body()
                inv = (body or {}).get('inventory')
                if not isinstance(inv, dict) or not isinstance(inv.get('systems'), list):
                    return self._send(400, {'error': 'inventory with systems expected'})
                t = time.monotonic()
                try:
                    out = matching.match(inv, scanner.store, scanner.data_dir)
                except Exception as e:                # noqa: BLE001 — report, don't drop the connection
                    log.exception('match failed')
                    return self._send(500, {'error': f'{type(e).__name__}: {e}'})
                out['duration_s'] = round(time.monotonic() - t, 1)
                out['data_version'] = scanner.status()['data_version']
                return self._send(200, out)
            return self._send(404, {'error': 'not found'})
    return Handler


def main():
    logging.basicConfig(level=os.environ.get('LOG_LEVEL', 'INFO'), format='%(asctime)s %(name)s %(levelname)s %(message)s')
    scanner = Scanner(DATA_DIR)
    threading.Thread(target=scanner.loop, daemon=True, name='refresher').start()
    srv = ThreadingHTTPServer(('0.0.0.0', PORT), make_handler(scanner))   # noqa: S104 — reachable from its own network only
    srv.daemon_threads = True
    log.info('scanner %s listening on %d, data in %s', VERSION, PORT, DATA_DIR)
    srv.serve_forever()


if __name__ == '__main__':
    main()
