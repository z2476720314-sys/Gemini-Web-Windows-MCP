import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

_OPEN = {'preparing', 'active'}
_TERMINAL = {'awaiting_review', 'canceled', 'failed'}
_JOB_FIELDS = ('pid', 'status', 'exit_code')
_SCHEMA = '''
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY NOT NULL,
    request_id TEXT UNIQUE,
    status TEXT NOT NULL,
    summary TEXT NOT NULL,
    project_ids TEXT NOT NULL,
    bindings TEXT NOT NULL DEFAULT '[]',
    next_step TEXT NOT NULL DEFAULT '',
    result_summary TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS task_request_options (
    task_id TEXT PRIMARY KEY NOT NULL REFERENCES tasks(id),
    fingerprint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS writers (
    tree_key TEXT PRIMARY KEY NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id)
);
CREATE TABLE IF NOT EXISTS checkpoints (
    sequence INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    note TEXT NOT NULL,
    next_step TEXT NOT NULL,
    checks TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    job_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    metadata TEXT NOT NULL,
    PRIMARY KEY (task_id, job_id)
);
'''


class WriterConflict(ValueError):
    def __init__(self, tree_key: str, task_id: str):
        self.tree_key = tree_key
        self.task_id = task_id
        super().__init__(f'Tree {tree_key} already has an active writer in task {task_id}.')


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec='microseconds')


def _short_text(value: object, field: str, *, required: bool = True) -> str:
    if not isinstance(value, str) or len(value) > 2000 or (required and not value.strip()):
        raise ValueError(f'{field} must be short text (up to 2000 characters).')
    return value.strip()


def _job_metadata(job: dict) -> dict:
    metadata = {field: job[field] for field in _JOB_FIELDS if field in job}
    for field in ('pid', 'exit_code'):
        value = metadata.get(field)
        if value is not None and type(value) is not int:
            raise ValueError(f'Job {field} must be an integer.')
    if 'status' in metadata:
        metadata['status'] = _short_text(metadata['status'], 'Job status')
    return metadata


class TaskStore:
    """Persist task metadata and reserve each concrete writable tree in SQLite."""

    def __init__(self, database: Path):
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.database)) as connection:
            connection.executescript(_SCHEMA)

    @contextmanager
    def _transaction(self, *, write: bool = False):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.row_factory = sqlite3.Row
            connection.execute('PRAGMA foreign_keys = ON')
            connection.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield connection

    @staticmethod
    def _task_row(connection, task_id: str) -> sqlite3.Row:
        row = connection.execute('SELECT * FROM tasks WHERE id = ?', (task_id,)).fetchone()
        if row is None:
            raise KeyError(task_id)
        return row

    @staticmethod
    def _snapshot(connection, row: sqlite3.Row) -> dict:
        task = dict(row)
        del task['request_id']
        for field in ('project_ids', 'bindings'):
            task[field] = json.loads(task[field])
        task['primary_project_id'] = task['project_ids'][0]
        task['checkpoints'] = [
            {**checkpoint, 'checks': json.loads(checkpoint['checks'])}
            for checkpoint in connection.execute('''
                SELECT note, next_step, checks, created_at FROM checkpoints
                WHERE task_id = ? ORDER BY sequence
            ''', (row['id'],))
        ]
        task['jobs'] = [
            {'id': job['job_id'], 'job_id': job['job_id'], 'project_id': job['project_id'],
             **json.loads(job['metadata'])}
            for job in connection.execute('''
                SELECT job_id, project_id, metadata FROM jobs WHERE task_id = ? ORDER BY rowid
            ''', (row['id'],))
        ]
        return task

    def create_task(self, summary: str, project_ids: list[str], request_id: str | None = None,
                    *, request_options: dict | None = None) -> dict:
        summary = _short_text(summary, 'Task summary')
        if not isinstance(project_ids, list) or not project_ids:
            raise ValueError('A task must include at least one project.')
        project_ids = [_short_text(project_id, 'Project ID') for project_id in project_ids]
        if len(set(project_ids)) != len(project_ids):
            raise ValueError('A task cannot contain duplicate project IDs.')
        fingerprint = None
        if request_id is not None:
            request_id = _short_text(request_id, 'Request ID')
            if request_options:
                options = json.dumps(request_options, sort_keys=True, separators=(',', ':'), allow_nan=False)
                fingerprint = sha256(options.encode('utf-8')).hexdigest()

        with self._transaction(write=True) as connection:
            if request_id is not None:
                existing = connection.execute(
                    'SELECT * FROM tasks WHERE request_id = ?', (request_id,),
                ).fetchone()
                if existing is not None:
                    previous = connection.execute(
                        'SELECT fingerprint FROM task_request_options WHERE task_id = ?', (existing['id'],),
                    ).fetchone()
                    previous_fingerprint = previous['fingerprint'] if previous is not None else None
                    if (existing['summary'] != summary or json.loads(existing['project_ids']) != project_ids
                            or previous_fingerprint != fingerprint):
                        raise ValueError('This request ID was already used with different task details.')
                    return {**self._snapshot(connection, existing), 'created_now': False}

            task_id = uuid4().hex
            now = _now()
            connection.execute('''
                INSERT INTO tasks (id, request_id, status, summary, project_ids, created_at, updated_at)
                VALUES (?, ?, 'preparing', ?, ?, ?, ?)
            ''', (task_id, request_id, summary, json.dumps(project_ids), now, now))
            if fingerprint is not None:
                connection.execute('INSERT INTO task_request_options (task_id, fingerprint) VALUES (?, ?)',
                                   (task_id, fingerprint))
            return {**self._snapshot(connection, self._task_row(connection, task_id)), 'created_now': True}

    def activate_task(self, task_id: str, bindings: list[dict]) -> dict:
        with self._transaction(write=True) as connection:
            task = self._task_row(connection, task_id)
            by_project = {binding['project_id']: binding for binding in bindings}
            project_ids = json.loads(task['project_ids'])
            if len(by_project) != len(bindings) or set(by_project) != set(project_ids):
                raise ValueError('Bindings must cover each task project exactly once.')
            bindings = [by_project[project_id] for project_id in project_ids]
            tree_keys = set()
            for binding in bindings:
                tree_key = binding['tree_key']
                if not isinstance(tree_key, str) or not tree_key.strip():
                    raise ValueError('Each binding must have a concrete tree key.')
                tree_keys.add(tree_key)
            if task['status'] == 'active' and json.loads(task['bindings']) == bindings:
                return self._snapshot(connection, task)
            if task['status'] != 'preparing':
                raise ValueError('Only preparing tasks can claim new trees.')

            for tree_key in sorted(tree_keys):
                owner = connection.execute('SELECT task_id FROM writers WHERE tree_key = ?', (tree_key,)).fetchone()
                if owner is not None:
                    raise WriterConflict(tree_key, owner['task_id'])
                connection.execute('INSERT INTO writers (tree_key, task_id) VALUES (?, ?)', (tree_key, task_id))
            connection.execute('''
                UPDATE tasks SET status = 'active', bindings = ?, updated_at = ? WHERE id = ?
            ''', (json.dumps(bindings), _now(), task_id))
            return self._snapshot(connection, self._task_row(connection, task_id))

    def get_task(self, task_id: str) -> dict:
        with self._transaction() as connection:
            return self._snapshot(connection, self._task_row(connection, task_id))

    def preparing_ids(self) -> list[str]:
        with self._transaction() as connection:
            return [row['id'] for row in connection.execute("SELECT id FROM tasks WHERE status = 'preparing'")]

    def open_for_project(self, project_id: str) -> list[dict]:
        with self._transaction() as connection:
            rows = connection.execute('''
                SELECT * FROM tasks WHERE status IN ('preparing', 'active')
                AND EXISTS (SELECT 1 FROM json_each(tasks.project_ids) WHERE value = ?)
                ORDER BY updated_at DESC, id
            ''', (project_id,))
            return [self._snapshot(connection, row) for row in rows]

    def checkpoint(self, task_id: str, note: str, next_step: str,
                   checks: list[str | dict] | None = None) -> dict:
        note = _short_text(note, 'Checkpoint note')
        next_step = _short_text(next_step, 'Next step', required=False)
        if checks is None:
            checks = []
        if not isinstance(checks, list):
            raise TypeError('Checks must be a list of short summaries or status objects.')
        safe_checks: list[str | dict] = []
        for check in checks:
            if isinstance(check, dict):
                safe_checks.append({
                    field: _short_text(value, 'Check detail') if isinstance(value, str) else value
                    for field, value in check.items()
                    if field in {'name', 'check', 'status', 'result', 'passed', 'exit_code'}
                    and isinstance(value, (str, bool, int))
                })
            else:
                safe_checks.append(_short_text(check, 'Check summary'))
        with self._transaction(write=True) as connection:
            task = self._task_row(connection, task_id)
            if task['status'] not in _OPEN:
                raise ValueError('Only open tasks can receive checkpoints.')
            now = _now()
            connection.execute('''
                INSERT INTO checkpoints (task_id, note, next_step, checks, created_at) VALUES (?, ?, ?, ?, ?)
            ''', (task_id, note, next_step, json.dumps(safe_checks), now))
            connection.execute('UPDATE tasks SET next_step = ?, updated_at = ? WHERE id = ?', (next_step, now, task_id))
            return self._snapshot(connection, self._task_row(connection, task_id))

    def record_job(self, task_id: str, project_id: str, job: dict) -> None:
        job_id = _short_text(job.get('job_id', job.get('id')), 'Job ID')
        metadata = _job_metadata(job)
        with self._transaction(write=True) as connection:
            task = self._task_row(connection, task_id)
            if task['status'] != 'active' or project_id not in json.loads(task['project_ids']):
                raise ValueError('A job must be bound to a project within an active task.')
            existing = connection.execute(
                'SELECT project_id FROM jobs WHERE task_id = ? AND job_id = ?', (task_id, job_id),
            ).fetchone()
            if existing is not None:
                if existing['project_id'] != project_id:
                    raise ValueError('The job is already bound to a different project.')
                return
            connection.execute('''
                INSERT INTO jobs (task_id, job_id, project_id, metadata) VALUES (?, ?, ?, ?)
            ''', (task_id, job_id, project_id, json.dumps(metadata)))
            connection.execute('UPDATE tasks SET updated_at = ? WHERE id = ?', (_now(), task_id))

    def update_job(self, task_id: str, job_id: str, job: dict) -> None:
        update = _job_metadata(job)
        with self._transaction(write=True) as connection:
            row = connection.execute(
                'SELECT metadata FROM jobs WHERE task_id = ? AND job_id = ?', (task_id, job_id),
            ).fetchone()
            if row is None:
                raise KeyError(job_id)
            metadata = json.loads(row['metadata'])
            # A confirmed process exit takes precedence over any later lookup.
            if metadata.get('status') in {'completed', 'stopped'} and metadata.get('exit_code') is not None:
                return
            if all(metadata.get(field) == value for field, value in update.items()):
                return
            connection.execute('UPDATE jobs SET metadata = ? WHERE task_id = ? AND job_id = ?', (
                json.dumps({**metadata, **update}), task_id, job_id,
            ))
            connection.execute('UPDATE tasks SET updated_at = ? WHERE id = ?', (_now(), task_id))

    def finish_task(self, task_id: str, status: str, summary: str = '') -> dict:
        if status not in _TERMINAL:
            raise ValueError('Unknown terminal task status.')
        summary = _short_text(summary, 'Result summary', required=False)
        with self._transaction(write=True) as connection:
            task = self._task_row(connection, task_id)
            if task['status'] == status and task['result_summary'] == summary:
                return self._snapshot(connection, task)
            if task['status'] not in _OPEN or (status == 'awaiting_review' and task['status'] != 'active'):
                raise ValueError(f'Task status cannot change from {task["status"]} to {status}.')
            connection.execute('''
                UPDATE tasks SET status = ?, result_summary = ?, updated_at = ? WHERE id = ?
            ''', (status, summary, _now(), task_id))
            connection.execute('DELETE FROM writers WHERE task_id = ?', (task_id,))
            return self._snapshot(connection, self._task_row(connection, task_id))

    def writer_for(self, tree_key: str) -> str | None:
        with self._transaction() as connection:
            row = connection.execute('SELECT task_id FROM writers WHERE tree_key = ?', (tree_key,)).fetchone()
            return row['task_id'] if row is not None else None
