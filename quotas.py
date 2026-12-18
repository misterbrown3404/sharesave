"""Process-shared, single-host abuse limits backed by transactional SQLite."""
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager, closing

REQUEST_WINDOW = 60
BYTE_WINDOW = 3600
LEASE_SECONDS = 120
CLIENT_REQUESTS = 12
GLOBAL_REQUESTS = 120
CLIENT_BYTES = 128 * 1024 * 1024
GLOBAL_BYTES = 1024 * 1024 * 1024
CLIENT_ACTIVE = 2
GLOBAL_ACTIVE = 4


class QuotaExceeded(Exception):
    def __init__(self, detail, status=429, retry_after=60):
        super().__init__(detail)
        self.detail = detail
        self.status = status
        self.retry_after = retry_after


class SharedQuota:
    def __init__(self, path):
        self.path = str(path)
        with self.transaction() as db:
            db.execute('CREATE TABLE IF NOT EXISTS events (kind TEXT NOT NULL, peer TEXT NOT NULL, cost INTEGER NOT NULL, created REAL NOT NULL)')
            db.execute('CREATE INDEX IF NOT EXISTS events_by_kind_peer_time ON events (kind, peer, created)')
            db.execute('CREATE TABLE IF NOT EXISTS leases (token TEXT PRIMARY KEY, peer TEXT NOT NULL, expires REAL NOT NULL)')
            db.execute('CREATE INDEX IF NOT EXISTS leases_by_peer_expires ON leases (peer, expires)')

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=2, isolation_level=None)) as db:
            db.execute('PRAGMA busy_timeout=2000')
            db.execute('BEGIN IMMEDIATE')
            try:
                yield db
                db.commit()
            except Exception:
                db.rollback()
                raise

    def acquire(self, peer):
        now = time.time()
        token = uuid.uuid4().hex
        with self.transaction() as db:
            db.execute('DELETE FROM events WHERE created < ?', (now - BYTE_WINDOW,))
            db.execute('DELETE FROM leases WHERE expires < ?', (now,))
            client_requests = db.execute('SELECT COUNT(*) FROM events WHERE kind=? AND peer=? AND created>=?', ('request', peer, now - REQUEST_WINDOW)).fetchone()[0]
            global_requests = db.execute('SELECT COUNT(*) FROM events WHERE kind=? AND created>=?', ('request', now - REQUEST_WINDOW)).fetchone()[0]
            if client_requests >= CLIENT_REQUESTS or global_requests >= GLOBAL_REQUESTS:
                raise QuotaExceeded('Too many requests. Try again in a minute.')
            client_active = db.execute('SELECT COUNT(*) FROM leases WHERE peer=?', (peer,)).fetchone()[0]
            global_active = db.execute('SELECT COUNT(*) FROM leases').fetchone()[0]
            if client_active >= CLIENT_ACTIVE or global_active >= GLOBAL_ACTIVE:
                raise QuotaExceeded('Server is busy. Please retry shortly.', 503, 5)
            db.execute('INSERT INTO events VALUES (?,?,?,?)', ('request', peer, 1, now))
            db.execute('INSERT INTO leases VALUES (?,?,?)', (token, peer, now + LEASE_SECONDS))
        return token

    def reserve_bytes(self, token, peer, size):
        if size < 0:
            raise ValueError('Negative file size')
        now = time.time()
        with self.transaction() as db:
            lease = db.execute('SELECT peer FROM leases WHERE token=? AND expires>=?', (token, now)).fetchone()
            if not lease or lease[0] != peer:
                raise QuotaExceeded('Transfer reservation expired. Please retry.', 503, 5)
            client_used = db.execute('SELECT COALESCE(SUM(cost),0) FROM events WHERE kind=? AND peer=? AND created>=?', ('bytes', peer, now - BYTE_WINDOW)).fetchone()[0]
            global_used = db.execute('SELECT COALESCE(SUM(cost),0) FROM events WHERE kind=? AND created>=?', ('bytes', now - BYTE_WINDOW)).fetchone()[0]
            if client_used + size > CLIENT_BYTES or global_used + size > GLOBAL_BYTES:
                raise QuotaExceeded('Hourly download allowance reached. Try again later.', 429, 3600)
            db.execute('INSERT INTO events VALUES (?,?,?,?)', ('bytes', peer, size, now))

    def release(self, token):
        with self.transaction() as db:
            db.execute('DELETE FROM leases WHERE token=?', (token,))

    def health(self):
        if not os.path.isfile(self.path):
            raise sqlite3.OperationalError('Quota store is missing.')
        with closing(sqlite3.connect(self.path, timeout=2)) as db:
            db.execute('SELECT 1 FROM events LIMIT 1').fetchone()
            db.execute('SELECT 1 FROM leases LIMIT 1').fetchone()
        return True
