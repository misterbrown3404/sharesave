"""Short-lived, single-use download handoff for the iOS Shortcut endpoint.

The Shortcut endpoint stages one validated file (at most 32 MiB) in a private
temporary directory, records a random single-use token bound to the requesting
client identity, and expires the handoff after a short TTL. Files are deleted
when downloaded, when the link expires, or on cleanup/restart recovery.

This store is single-instance SQLite, like the quota store. It does not log
source URLs and clears stored source URLs as soon as a job becomes ready or
fails.
"""
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import time
from contextlib import contextmanager, closing
from pathlib import Path
from urllib.parse import urlsplit

PENDING_TTL = 300
FAILURE_TTL = 600
TOMBSTONE_GRACE = 600
DEFAULT_LINK_TTL = 600
DEFAULT_TEMP_ROOT = os.path.join(tempfile.gettempdir(), 'sharesave-shortcut')


class ShortcutFailure(Exception):
    def __init__(self, status, code, message, retry_after=None, job_id=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after
        self.job_id = job_id


class ShortcutStore:
    def __init__(self, db_path, root):
        self.db_path = str(db_path)
        self.root = str(root)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        Path(self.root).mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.transaction() as db:
            db.execute(
                'CREATE TABLE IF NOT EXISTS shortcut_jobs ('
                'id TEXT PRIMARY KEY, peer TEXT NOT NULL, state TEXT NOT NULL, '
                'created REAL NOT NULL, updated REAL NOT NULL, expires REAL NOT NULL, '
                'ttl REAL NOT NULL DEFAULT 600, url TEXT, format_id TEXT, kind TEXT, '
                'source TEXT, platform_label TEXT, title TEXT, name TEXT, mime TEXT, '
                'size INTEGER, tempdir TEXT, token TEXT UNIQUE, error_status INTEGER, '
                'error_code TEXT, error_message TEXT, error_retry_after INTEGER, '
                'idempotency_key TEXT, staged_bytes INTEGER NOT NULL DEFAULT 0, stage_total INTEGER)'
            )
            columns = {row['name'] for row in db.execute('PRAGMA table_info(shortcut_jobs)').fetchall()}
            if 'idempotency_key' not in columns:
                db.execute('ALTER TABLE shortcut_jobs ADD COLUMN idempotency_key TEXT')
            if 'staged_bytes' not in columns:
                db.execute('ALTER TABLE shortcut_jobs ADD COLUMN staged_bytes INTEGER NOT NULL DEFAULT 0')
            if 'stage_total' not in columns:
                db.execute('ALTER TABLE shortcut_jobs ADD COLUMN stage_total INTEGER')
            db.execute('CREATE INDEX IF NOT EXISTS shortcut_jobs_expires ON shortcut_jobs (expires)')
            db.execute('CREATE INDEX IF NOT EXISTS shortcut_jobs_peer ON shortcut_jobs (peer)')
            db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS shortcut_jobs_idempotency "
                "ON shortcut_jobs (peer, idempotency_key) WHERE idempotency_key IS NOT NULL "
                "AND state IN ('queued', 'processing', 'ready')"
            )
        try:
            os.chmod(self.root, 0o700)
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.db_path, timeout=2, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA busy_timeout=2000')
            db.execute('BEGIN IMMEDIATE')
            try:
                yield db
                db.commit()
            except Exception:
                db.rollback()
                raise

    @staticmethod
    def _row(row):
        return dict(row) if row is not None else None

    def _safe_remove(self, path):
        if not path:
            return
        try:
            root = Path(self.root).resolve()
            target = Path(str(path)).resolve()
            target.relative_to(root)
            if target == root:
                return
            shutil.rmtree(target, ignore_errors=True)
        except (OSError, ValueError):
            pass

    def new_job_dir(self, job_id):
        Path(self.root).mkdir(parents=True, exist_ok=True, mode=0o700)
        safe = re.sub(r'[^A-Za-z0-9_-]', '', str(job_id))[:48] or 'job'
        return tempfile.mkdtemp(prefix=safe + '-', dir=self.root)

    def purge(self):
        now = time.time()
        removed = []
        with self.transaction() as db:
            expired = db.execute(
                "SELECT id, tempdir FROM shortcut_jobs "
                "WHERE expires < ? AND state IN ('queued', 'processing', 'ready')", (now,)
            ).fetchall()
            for row in expired:
                if row['tempdir']:
                    removed.append(row['tempdir'])
                db.execute(
                    "UPDATE shortcut_jobs SET tempdir=NULL, url=NULL, updated=?, state='expired' "
                    'WHERE id=?', (now, row['id'])
                )
            db.execute('DELETE FROM shortcut_jobs WHERE expires < ?', (now - TOMBSTONE_GRACE,))
        for path in removed:
            self._safe_remove(path)

    def create_job(self, peer, url, format_id=None, state='queued', idempotency_key=None):
        self.purge()
        now = time.time()
        job_id = secrets.token_urlsafe(24)
        duplicate = None
        try:
            with self.transaction() as db:
                if idempotency_key:
                    existing = db.execute(
                        "SELECT * FROM shortcut_jobs WHERE peer=? AND idempotency_key=? "
                        "AND state IN ('queued','processing','ready') AND expires>=?",
                        (peer, idempotency_key, now)
                    ).fetchone()
                    if existing:
                        duplicate = self._row(existing)
                if duplicate is None:
                    db.execute(
                        'INSERT INTO shortcut_jobs '
                        '(id, peer, state, created, updated, expires, ttl, url, format_id, idempotency_key) '
                        'VALUES (?,?,?,?,?,?,?,?,?,?)',
                        (job_id, peer, state, now, now, now + PENDING_TTL, DEFAULT_LINK_TTL,
                         url, format_id, idempotency_key)
                    )
                    row = db.execute('SELECT * FROM shortcut_jobs WHERE id=?', (job_id,)).fetchone()
                    duplicate = self._row(row)
        except sqlite3.IntegrityError:
            if not idempotency_key:
                raise
            with self.transaction() as db:
                existing = db.execute(
                    "SELECT * FROM shortcut_jobs WHERE peer=? AND idempotency_key=? "
                    "AND state IN ('queued','processing','ready') AND expires>=?",
                    (peer, idempotency_key, now)
                ).fetchone()
            if not existing:
                raise
            duplicate = self._row(existing)
        result = duplicate
        result['deduplicated'] = bool(idempotency_key and result['id'] != job_id)
        return result

    def set_processing(self, job_id):
        now = time.time()
        with self.transaction() as db:
            result = db.execute(
                "UPDATE shortcut_jobs SET state='processing', updated=? "
                "WHERE id=? AND state='queued'", (now, job_id)
            )
            return result.rowcount == 1

    def set_ready(self, job_id, *, tempdir, name, mime, size, kind, source,
                  platform_label, title, format_id, ttl):
        now = time.time()
        token = secrets.token_urlsafe(32)
        with self.transaction() as db:
            row = db.execute('SELECT expires, state FROM shortcut_jobs WHERE id=?', (job_id,)).fetchone()
            if not row or row['state'] not in ('processing', 'queued') or row['expires'] < now:
                return None
            db.execute(
                "UPDATE shortcut_jobs SET state='ready', updated=?, expires=?, ttl=?, "
                'url=NULL, format_id=?, kind=?, source=?, platform_label=?, title=?, name=?, mime=?, '
                'size=?, tempdir=?, token=?, staged_bytes=?, stage_total=?, '
                'error_status=NULL, error_code=NULL, error_message=NULL, '
                "error_retry_after=NULL WHERE id=?",
                (now, now + ttl, ttl, format_id, kind, source, platform_label, title, name, mime,
                 size, tempdir, token, int(size), int(size), job_id)
            )
            updated = db.execute('SELECT * FROM shortcut_jobs WHERE id=?', (job_id,)).fetchone()
        return self._row(updated)

    def set_failed(self, job_id, status, code, message, retry_after=None, ttl=FAILURE_TTL):
        now = time.time()
        tempdir = None
        with self.transaction() as db:
            row = db.execute('SELECT tempdir FROM shortcut_jobs WHERE id=?', (job_id,)).fetchone()
            tempdir = row['tempdir'] if row else None
            db.execute(
                "UPDATE shortcut_jobs SET state='failed', updated=?, expires=?, url=NULL, "
                'tempdir=NULL, token=NULL, idempotency_key=NULL, staged_bytes=0, stage_total=NULL, '
                'error_status=?, error_code=?, error_message=?, error_retry_after=? WHERE id=?',
                (now, now + ttl, status, code, message, retry_after, job_id)
            )
            updated = db.execute('SELECT * FROM shortcut_jobs WHERE id=?', (job_id,)).fetchone()
        if tempdir:
            self._safe_remove(tempdir)
        return self._row(updated)

    def find_active_by_key(self, peer, idempotency_key):
        if not idempotency_key:
            return None
        self.purge()
        now = time.time()
        with self.transaction() as db:
            row = db.execute(
                "SELECT * FROM shortcut_jobs WHERE peer=? AND idempotency_key=? "
                "AND state IN ('queued','processing','ready') AND expires>=?",
                (peer, idempotency_key, now)
            ).fetchone()
        return self._row(row)

    def set_progress(self, job_id, staged_bytes, stage_total=None):
        if not isinstance(staged_bytes, int) or isinstance(staged_bytes, bool) or staged_bytes < 0:
            return
        total = stage_total if isinstance(stage_total, int) and not isinstance(stage_total, bool) and stage_total >= 0 else None
        now = time.time()
        with self.transaction() as db:
            db.execute(
                "UPDATE shortcut_jobs SET staged_bytes=?, stage_total=?, updated=? "
                "WHERE id=? AND state IN ('queued','processing')",
                (staged_bytes, total, now, job_id)
            )

    def get_job(self, job_id, peer):
        self.purge()
        now = time.time()
        with self.transaction() as db:
            row = db.execute('SELECT * FROM shortcut_jobs WHERE id=?', (job_id,)).fetchone()
        if not row or row['peer'] != peer:
            return ('not_found', None)
        row = self._row(row)
        if row['expires'] < now or row['state'] in ('expired', 'delivered', 'delivering'):
            return ('expired', row)
        return ('ok', row)

    def claim(self, token, peer):
        self.purge()
        now = time.time()
        with self.transaction() as db:
            row = db.execute('SELECT * FROM shortcut_jobs WHERE token=?', (token,)).fetchone()
            if not row or row['peer'] != peer:
                return ('not_found', None)
            row = self._row(row)
            if row['state'] in ('delivered', 'expired', 'delivering'):
                return ('expired', row)
            if row['state'] != 'ready' or row['expires'] < now:
                return ('expired', row)
            db.execute(
                "UPDATE shortcut_jobs SET state='delivering', updated=? WHERE id=? AND state='ready'",
                (now, row['id'])
            )
            claimed = db.execute('SELECT * FROM shortcut_jobs WHERE id=?', (row['id'],)).fetchone()
        return ('ok', self._row(claimed))

    def mark_delivered(self, job_id):
        now = time.time()
        tempdir = None
        with self.transaction() as db:
            row = db.execute('SELECT ttl, tempdir FROM shortcut_jobs WHERE id=?', (job_id,)).fetchone()
            ttl = row['ttl'] if row else DEFAULT_LINK_TTL
            tempdir = row['tempdir'] if row else None
            db.execute(
                "UPDATE shortcut_jobs SET state='delivered', tempdir=NULL, updated=?, expires=? "
                "WHERE id=? AND state='delivering'", (now, now + ttl, job_id)
            )
        if tempdir:
            self._safe_remove(tempdir)

    def health(self):
        db_ok = False
        tmp_ok = False
        try:
            if os.path.isfile(self.db_path):
                with closing(sqlite3.connect(self.db_path, timeout=2)) as db:
                    db.execute('SELECT 1 FROM shortcut_jobs LIMIT 1').fetchone()
                db_ok = True
        except (sqlite3.Error, OSError):
            db_ok = False
        try:
            root = Path(self.root)
            tmp_ok = root.is_dir() and os.access(root, os.W_OK | os.X_OK | os.R_OK)
        except OSError:
            tmp_ok = False
        return db_ok, tmp_ok

    def counts(self):
        if not os.path.isfile(self.db_path):
            raise sqlite3.OperationalError('Shortcut store is missing.')
        counts = {state: 0 for state in (
            'queued', 'processing', 'ready', 'delivering', 'delivered', 'failed', 'expired',
        )}
        with closing(sqlite3.connect(self.db_path, timeout=2)) as db:
            rows = db.execute('SELECT state, COUNT(*) FROM shortcut_jobs GROUP BY state').fetchall()
        for state, count in rows:
            key = str(state)
            if key in counts:
                counts[key] = int(count)
        return counts

    def recover(self):
        """Clear interrupted jobs and orphaned staging directories after restart."""
        now = time.time()
        with self.transaction() as db:
            db.execute(
                "UPDATE shortcut_jobs SET state='failed', updated=?, expires=?, url=NULL, "
                'tempdir=NULL, token=NULL, idempotency_key=NULL, staged_bytes=0, stage_total=NULL, '
                'error_status=503, error_code=?, error_message=? '
                "WHERE state IN ('queued', 'processing')",
                (now, now + FAILURE_TTL, 'server_restarted',
                 'The server restarted before this download was ready. Request a new link.')
            )
            ready = db.execute(
                "SELECT id, tempdir FROM shortcut_jobs WHERE state='ready' AND tempdir IS NOT NULL"
            ).fetchall()
            missing = []
            for row in ready:
                path = row['tempdir']
                try:
                    root = Path(self.root).resolve()
                    target = Path(str(path)).resolve() if path else None
                    valid = bool(target and target != root and target.is_dir())
                    if valid:
                        target.relative_to(root)
                        valid = any(p.is_file() for p in target.iterdir())
                except (OSError, ValueError):
                    valid = False
                if not valid:
                    missing.append(row['id'])
            for job_id in missing:
                db.execute(
                    "UPDATE shortcut_jobs SET state='expired', tempdir=NULL, updated=? WHERE id=?",
                    (now, job_id)
                )
            referenced = {row['tempdir'] for row in db.execute(
                "SELECT tempdir FROM shortcut_jobs WHERE tempdir IS NOT NULL"
            ).fetchall() if row['tempdir']}
        try:
            root = Path(self.root)
            for child in root.iterdir():
                if str(child) not in referenced:
                    self._safe_remove(child)
        except OSError:
            pass
        self.purge()


def link_ttl():
    try:
        value = int(os.environ.get('SHARESAVE_SHORTCUT_TTL', str(DEFAULT_LINK_TTL)))
    except (TypeError, ValueError):
        value = DEFAULT_LINK_TTL
    return min(3600, max(60, value))


def ios_shortcut_link():
    raw = (os.environ.get('SHARESAVE_IOS_SHORTCUT_URL') or '').strip()
    if not raw:
        return None, None
    error = 'SHARESAVE_IOS_SHORTCUT_URL must be an https://www.icloud.com/shortcuts/... link.'
    try:
        u = urlsplit(raw)
        if (u.scheme != 'https' or u.hostname not in ('www.icloud.com', 'icloud.com') or
                u.username or u.password or u.port not in (None, 443) or u.query or
                u.fragment or not re.fullmatch(r'/shortcuts/[A-Za-z0-9_-]{6,128}/?', u.path)):
            return None, error
    except ValueError:
        return None, error
    return raw, None


def safe_download_target(mime):
    return 'photos' if str(mime or '').startswith(('video/', 'image/')) else 'files'
