"""
store.py — the scanner's own vulnerability data (SQLite in the scanner's volume).

What the downloads are condensed to: MSRC fixes for Windows and .NET Framework (one row per CVE + product), CISA KEV, EPSS,
end-of-life dates, and the state of every source (last refresh, age of its data, last error). Grype keeps its own
database next to it; the winget index is kept as the file Microsoft publishes.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time

SCHEMA = '''
CREATE TABLE IF NOT EXISTS sources (
    name        TEXT PRIMARY KEY,
    refreshed   REAL,              -- last successful refresh (epoch seconds)
    built       TEXT,              -- the data's own date, as the source states it
    detail      TEXT,              -- e.g. how many rows, which months
    error       TEXT,              -- last failure, cleared by the next success
    tried       REAL
);
CREATE TABLE IF NOT EXISTS msrc_docs (
    id          TEXT PRIMARY KEY,  -- e.g. 2026-Dec
    current     TEXT,              -- CurrentReleaseDate when it was read
    dotnet      INTEGER NOT NULL DEFAULT 1   -- its .NET Framework rows were read too (0: a store from before)
);
CREATE TABLE IF NOT EXISTS msrc (
    cve         TEXT NOT NULL,
    product_id  TEXT NOT NULL,
    product     TEXT NOT NULL,
    build       TEXT NOT NULL,     -- the build family the fix is for: 10.0.14393
    fixed_ubr   INTEGER NOT NULL,  -- the revision it is fixed in: 9784
    kb          TEXT,
    severity    TEXT,
    exploited   INTEGER NOT NULL DEFAULT 0,
    cvss        REAL,
    title       TEXT,
    doc         TEXT NOT NULL,
    PRIMARY KEY (cve, product_id, doc)
);
CREATE INDEX IF NOT EXISTS ix_msrc_build ON msrc (build);
CREATE TABLE IF NOT EXISTS msrc_dotnet (
    cve         TEXT NOT NULL,
    product_id  TEXT NOT NULL,
    product     TEXT NOT NULL,     -- Microsoft .NET Framework 3.5 AND 4.8 on Windows Server 2019
    os_name     TEXT NOT NULL,     -- Windows Server 2019
    family      TEXT,              -- the 4.x line: 4.8.1, 4.8, 4.6.2-4.7.2; NULL for a 3.5-only product
    with_35     INTEGER NOT NULL,  -- the product includes 3.5 (the 2.0.50727 runtime)
    fixed_v4    TEXT,              -- file version the fix brings, 4.x runtime: 4.8.4813.0
    fixed_v2    TEXT,              -- same for the 2.0.50727 runtime (3.5): 2.0.50727.9077
    kb          TEXT,
    severity    TEXT,
    exploited   INTEGER NOT NULL DEFAULT 0,
    cvss        REAL,
    title       TEXT,
    doc         TEXT NOT NULL,
    PRIMARY KEY (cve, product_id, doc, kb)
);
CREATE INDEX IF NOT EXISTS ix_msrc_dotnet_os ON msrc_dotnet (os_name);
CREATE TABLE IF NOT EXISTS kev (
    cve         TEXT PRIMARY KEY,
    added       TEXT,
    due         TEXT,
    ransomware  TEXT,
    name        TEXT,
    vendor      TEXT,              -- vendorProject: Microsoft, Fortinet, ...
    product     TEXT               -- .NET Framework, FortiOS, ...
);
CREATE TABLE IF NOT EXISTS epss (
    cve         TEXT PRIMARY KEY,
    score       REAL,
    percentile  REAL
);
CREATE TABLE IF NOT EXISTS eol (
    product     TEXT NOT NULL,     -- endoflife.date product: ubuntu, windows-server, ...
    cycle       TEXT NOT NULL,
    eol         TEXT,              -- ISO date, 'false' when not set
    support     TEXT,
    extended    TEXT,
    lts         INTEGER,
    latest      TEXT,              -- newest version / build of the cycle (Windows: 10.0.14393)
    label       TEXT,
    PRIMARY KEY (product, cycle)
);
'''


class Store:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        self.path = path
        self._lock = threading.Lock()
        with self.connect() as c:
            c.executescript(SCHEMA)
            have = {r['name'] for r in c.execute('PRAGMA table_info(kev)')}
            for col in ('vendor', 'product'):                  # stores made before the not-checked list
                if col not in have:
                    c.execute(f'ALTER TABLE kev ADD COLUMN {col} TEXT')
            if 'dotnet' not in {r['name'] for r in c.execute('PRAGMA table_info(msrc_docs)')}:
                # stores made before .NET Framework was read: every document read so far is read again once
                c.execute('ALTER TABLE msrc_docs ADD COLUMN dotnet INTEGER NOT NULL DEFAULT 0')

    def connect(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=60)
        c.row_factory = sqlite3.Row
        c.execute('PRAGMA journal_mode=WAL')
        return c

    def write(self):
        """One writer at a time (refreshes run in a background thread, matching only reads)."""
        return self._lock

    # --------------------------------------------------------------------- source state
    def source_ok(self, name: str, built: str | None, detail: str | None) -> None:
        now = time.time()
        with self.connect() as c:
            c.execute('''INSERT INTO sources (name, refreshed, built, detail, error, tried) VALUES (?, ?, ?, ?, NULL, ?)
                         ON CONFLICT (name) DO UPDATE SET refreshed = excluded.refreshed, built = excluded.built,
                         detail = excluded.detail, error = NULL, tried = excluded.tried''', (name, now, built, detail, now))

    def source_failed(self, name: str, error: str) -> None:
        now = time.time()
        with self.connect() as c:
            c.execute('''INSERT INTO sources (name, error, tried) VALUES (?, ?, ?)
                         ON CONFLICT (name) DO UPDATE SET error = excluded.error, tried = excluded.tried''',
                      (name, error[:500], now))

    def sources(self) -> dict:
        with self.connect() as c:
            return {r['name']: dict(r) for r in c.execute('SELECT * FROM sources')}
