import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

_ACTIVE = ('starting', 'running', 'stopping')


def _now() -> str:
    return datetime.now(UTC).isoformat()


class JobReceipts:
    """Store status and replay keys only. JobManager serializes access."""

    def __init__(self, path: Path | None):
        self.db = sqlite3.connect(str(path) if path is not None else ':memory:', check_same_thread=False, timeout=5)
        self.db.row_factory = sqlite3.Row
        if path is not None:
            self.db.execute('PRAGMA journal_mode=WAL')
        with self.db:
            self.db.execute('''CREATE TABLE IF NOT EXISTS receipts (
                job_id TEXT PRIMARY KEY, request_id TEXT UNIQUE, fingerprint TEXT,
                task_id TEXT, project_id TEXT, shell TEXT NOT NULL, created_at TEXT NOT NULL,
                pid INTEGER, status TEXT NOT NULL, exit_code INTEGER, timed_out INTEGER NOT NULL DEFAULT 0
            )''')
        self.interrupt_active()

    @staticmethod
    def _public(row: sqlite3.Row) -> dict:
        result = dict(row)
        result.pop('fingerprint')
        result['timed_out'] = bool(result['timed_out'])
        return result

    def reserve(self, job_id: str, request_id: str | None, fingerprint: str | None,
                task_id: str | None, project_id: str | None, shell: str) -> None:
        with self.db:
            self.db.execute('''DELETE FROM receipts WHERE status NOT IN ('starting','running','stopping')
                AND (created_at < ? OR (request_id IS NULL AND job_id NOT IN (
                    SELECT job_id FROM receipts ORDER BY created_at DESC LIMIT 256)))''',
                ((datetime.now(UTC) - timedelta(days=7)).isoformat(),))
            self.db.execute('''INSERT INTO receipts (job_id,request_id,fingerprint,task_id,project_id,shell,created_at,status)
                VALUES (?,?,?,?,?,?,?,'starting')''',
                (job_id, request_id, fingerprint, task_id, project_id, shell, _now()))

    def update(self, status: dict) -> None:
        values = (status.get('pid'), status['status'], status.get('exit_code'), int(bool(status.get('timed_out'))))
        with self.db:
            self.db.execute('''UPDATE receipts SET pid=?,status=?,exit_code=?,timed_out=? WHERE job_id=?
                AND (pid IS NOT ? OR status IS NOT ? OR exit_code IS NOT ? OR timed_out IS NOT ?)''',
                (*values, status['job_id'], *values))

    def find_request(self, request_id: str, fingerprint: str) -> dict | None:
        row = self.db.execute('SELECT * FROM receipts WHERE request_id=?', (request_id,)).fetchone()
        if row is None:
            return None
        if row['fingerprint'] != fingerprint:
            raise ValueError('This request_id already belongs to a different command or workspace.')
        return self._public(row)

    def get(self, job_id: str) -> dict:
        row = self.db.execute('SELECT * FROM receipts WHERE job_id=?', (job_id,)).fetchone()
        if row is None:
            raise ValueError('Unknown job ID.')
        return self._public(row)

    def recent(self, limit: int, active_only: bool) -> list[dict]:
        query = 'SELECT * FROM receipts'
        if active_only:
            query += " WHERE status IN ('starting','running','stopping')"
        rows = self.db.execute(query + ' ORDER BY created_at DESC LIMIT ?', (limit,)).fetchall()
        return [self._public(row) for row in rows]

    def interrupt_active(self) -> None:
        with self.db:
            self.db.execute("UPDATE receipts SET status='interrupted' WHERE status IN (?,?,?)", _ACTIVE)

    def close(self) -> None:
        try:
            self.interrupt_active()
        finally:
            self.db.close()
