"""Durable receipts for paid Flow submissions and their original image downloads."""

import asyncio
import json
import re
import sqlite3
from contextlib import AbstractAsyncContextManager, closing, contextmanager
from pathlib import Path
from typing import Protocol
from uuid import uuid4

_SCHEMA = '''
CREATE TABLE IF NOT EXISTS flow_jobs (
    job_id TEXT PRIMARY KEY NOT NULL,
    request_id TEXT UNIQUE,
    request_json TEXT NOT NULL,
    state_json TEXT NOT NULL,
    unresolved_project TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS unresolved_flow_project ON flow_jobs(unresolved_project);
'''


class FlowSubmissionDenied(PermissionError):
    """The caller declined local authorization before dispatching the Flow click."""


class _Page(Protocol):
    async def prepare(self, request: dict) -> dict: ...
    async def scan(self) -> dict: ...
    async def scan_agent(self, known_ids: set[str]) -> dict: ...
    async def submit(self) -> None: ...
    async def download(self, media_id: str, directory: Path, stem: str) -> Path: ...
    async def download_collection(self, media: list[dict], directory: Path, stem: str) -> tuple[Path, dict[str, str]]: ...


class _Browser(Protocol):
    def open(self, project_url: str | None) -> AbstractAsyncContextManager[_Page]: ...


def _reason(error: Exception) -> str:
    return str(error).strip() or type(error).__name__


def _outcomes(state: dict) -> set[str]:
    return {item['id'] for item in state['media'] + state['errors'] if item['id']}


def _settled_status(state: dict) -> str:
    downloads = sum('path' in item for item in state['media'])
    if downloads == state['requested_count']:
        return 'complete'
    if downloads:
        return 'partial'
    if state['media']:
        return 'download_failed'
    return 'failed'


class FlowQueue:
    """Serialize browser operations and resume a possibly submitted job without clicking again."""

    def __init__(self, db_path: Path, browser: _Browser, *, poll_seconds: float = 2,
                 generation_timeout: float = 180):
        self.database = Path(db_path)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self.browser = browser
        self.poll_seconds = poll_seconds
        self.generation_timeout = generation_timeout
        self._pending: dict[str, tuple[str, asyncio.Future[None]]] = {}
        self._worker: asyncio.Task[None] | None = None
        self._closed = False
        with self._connection() as connection:
            connection.executescript(_SCHEMA)

    @contextmanager
    def _connection(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.row_factory = sqlite3.Row
            yield connection

    def _load(self, job_id: str) -> tuple[dict, dict]:
        with self._connection() as connection:
            row = connection.execute(
                'SELECT request_json, state_json FROM flow_jobs WHERE job_id = ?', (job_id,),
            ).fetchone()
        if row is None:
            raise ValueError('Unknown Flow job ID.')
        return json.loads(row['request_json']), json.loads(row['state_json'])

    def _save(self, state: dict) -> None:
        with self._connection() as connection:
            connection.execute(
                'UPDATE flow_jobs SET state_json = ?, unresolved_project = ? WHERE job_id = ?',
                (json.dumps(state, ensure_ascii=False),
                 state['project_url'] if state.get('_unresolved') else None, state['job_id']),
            )

    def _owner(self, project_url: str | None) -> str | None:
        with self._connection() as connection:
            row = connection.execute(
                'SELECT job_id FROM flow_jobs WHERE unresolved_project = ?', (project_url,),
            ).fetchone()
        return row['job_id'] if row is not None else None

    def _check_project(self, project_url: str | None, job_id: str) -> None:
        owner = self._owner(project_url)
        if owner and owner != job_id:
            raise ValueError(f'Flow project has an unresolved submission in job {owner}. Resume that job first.')

    @staticmethod
    def _can_run(state: dict) -> bool:
        return state['status'] in {'queued', 'preparing', 'submitted', 'running'} or bool(state.get('_unresolved'))

    def _snapshot(self, state: dict) -> dict:
        result = {key: value for key, value in state.items() if not key.startswith('_')}
        result['can_resume'] = bool(state.get('_unresolved'))
        result['can_retry_download'] = any('path' not in item for item in state['media'])
        scheduled = self._pending.get(state['job_id'])
        result['active'] = scheduled is not None
        if scheduled:
            result['operation'] = scheduled[0]
        if state.get('mode') == 'agent' and state.get('scene_conflict'):
            result['can_retry_download'] = False
        return result

    def _schedule(self, job_id: str, operation: str) -> asyncio.Future[None] | None:
        pending = self._pending.get(job_id)
        if pending:
            return pending[1]
        if self._closed:
            return None
        future = asyncio.get_running_loop().create_future()
        self._pending[job_id] = (operation, future)
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._drain(), name='flow-image-queue')
        return future

    async def generate(self, request: dict, request_id: str | None = None) -> dict:
        if self._closed:
            raise RuntimeError('Flow job queue is closed.')
        payload = json.dumps(request, ensure_ascii=False, sort_keys=True)
        job_id = uuid4().hex
        state: dict = {
            'job_id': job_id,
            'status': 'queued',
            'project_url': request.get('project_url'),
            'requested_count': request['count'],
            'media': [],
            'errors': [],
        }
        if request.get('scenes'):
            state['mode'] = 'agent'
        with self._connection() as connection:
            connection.execute(
                'INSERT INTO flow_jobs (job_id, request_id, request_json, state_json) VALUES (?, ?, ?, ?) '
                'ON CONFLICT(request_id) DO NOTHING',
                (job_id, request_id, payload, json.dumps(state, ensure_ascii=False)),
            )
            if request_id is not None:
                row = connection.execute(
                    'SELECT request_json, state_json FROM flow_jobs WHERE request_id = ?', (request_id,),
                ).fetchone()
                if row['request_json'] != payload:
                    raise ValueError('This request_id already belongs to different Flow generation options.')
                state = json.loads(row['state_json'])
        if self._can_run(state):
            self._schedule(state['job_id'], 'reconcile' if '_baseline' in state else 'generate')
        return self._snapshot(state)

    async def wait(self, job_id: str, wait_seconds: float = 0) -> dict:
        _, state = self._load(job_id)
        pending = self._pending.get(job_id)
        future = pending[1] if pending else None
        if future is None and self._can_run(state):
            future = self._schedule(job_id, 'reconcile' if '_baseline' in state else 'generate')
        if future is not None and wait_seconds > 0:
            try:
                await asyncio.wait_for(asyncio.shield(future), wait_seconds)
            except TimeoutError:
                pass
            _, state = self._load(job_id)
        return self._snapshot(state)

    async def retry_download(self, job_id: str) -> dict:
        _, state = self._load(job_id)
        if any('path' not in item for item in state['media']):
            self._schedule(job_id, 'download')
        return self._snapshot(state)

    async def close(self) -> None:
        self._closed = True
        if self._worker is not None:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
        for _, future in self._pending.values():
            future.cancel()
        self._pending.clear()

    async def _drain(self) -> None:
        while self._pending:
            job_id = next(iter(self._pending))
            operation, future = self._pending[job_id]
            try:
                await self._execute(job_id, operation)
            except asyncio.CancelledError:
                future.cancel()
                raise
            except Exception as error:  # noqa: BLE001
                # A receipt failure is different from an upstream Flow failure.
                future.set_exception(error)
                future.exception()
            else:
                future.set_result(None)
            finally:
                del self._pending[job_id]

    async def _execute(self, job_id: str, operation: str) -> None:
        request, state = self._load(job_id)
        directory = Path(request['output_dir'])
        try:
            if operation == 'generate':
                self._check_project(state['project_url'], job_id)
                state['status'] = 'preparing'
                self._save(state)
            async with self.browser.open(state['project_url']) as page:
                if operation == 'generate':
                    await self._submit(page, request, state)
                if operation != 'download' and state.get('_unresolved'):
                    await self._collect(page, state)
                if state.get('mode') == 'agent':
                    await self._download_agent(page, state, directory, explicit=operation == 'download')
                else:
                    await self._download(page, state, directory, retry=operation == 'download')
        except sqlite3.Error:
            raise
        except Exception as error:  # noqa: BLE001
            state['error'] = _reason(error)
            if operation == 'download':
                for item in state['media']:
                    if 'path' not in item:
                        item['download_error'] = _reason(error)
            elif state.get('_unresolved'):
                state['status'] = 'interrupted'
        else:
            if not state.get('_unresolved'):
                state.pop('error', None)
        if not state.get('_unresolved'):
            state['status'] = _settled_status(state)
        self._save(state)

    async def _submit(self, page: _Page, request: dict, state: dict) -> None:
        prepared = await page.prepare(request)
        project_url = prepared['project_url']
        if not project_url:
            raise ValueError('Flow did not return its project URL.')
        self._check_project(project_url, state['job_id'])
        state.update({key: prepared[key] for key in ('project_url', 'quota', 'remaining') if key in prepared})
        self._save(state)
        baseline = await page.scan()
        existing_ids = {item['id'] for item in baseline['media'] + baseline['errors']}
        state['_baseline'] = sorted(existing_ids.union(baseline.get('seen_ids', [])))
        state['_unresolved'] = True
        state['status'] = 'submitted'
        # Commit before the click. A lost acknowledgement cannot safely be resubmitted.
        self._save(state)
        try:
            await page.submit()
        except FlowSubmissionDenied:
            state['_unresolved'] = False
            state.pop('_baseline')
            raise
        except Exception as error:  # noqa: BLE001
            state['submission_error'] = _reason(error)
            self._save(state)

    async def _collect(self, page: _Page, state: dict) -> None:
        state['status'] = 'running'
        state.pop('error', None)
        self._save(state)
        baseline = set(state['_baseline'])
        deadline = asyncio.get_running_loop().time() + self.generation_timeout
        budget = asyncio.timeout_at(deadline)
        try:
            async with budget:
                while state['_unresolved']:
                    if state.get('mode') == 'agent':
                        snapshot = await page.scan_agent(baseline | _outcomes(state))
                    else:
                        snapshot = await page.scan()
                    if self._record_snapshot(state, snapshot, baseline):
                        self._save(state)
                    if state['_unresolved']:
                        await asyncio.sleep(self.poll_seconds)
        except TimeoutError as error:
            if budget.expired():
                state['status'] = 'timed_out'
                state['error'] = 'Flow has not reported all requested outcomes. Resume this job to check again.'
            else:
                state['status'] = 'interrupted'
                state['error'] = _reason(error)
        except sqlite3.Error:
            raise
        except Exception as error:  # noqa: BLE001
            state['status'] = 'interrupted'
            state['error'] = _reason(error)
        self._save(state)

    @staticmethod
    def _record_snapshot(state: dict, snapshot: dict, baseline: set[str]) -> bool:
        if state.get('mode') == 'agent':
            return FlowQueue._record_agent_snapshot(state, snapshot, baseline)
        observed = (
            {item['id'] for item in snapshot['media'] + snapshot['errors'] if item['id']} - baseline
        )
        if len(_outcomes(state) | observed) > state['requested_count']:
            state['unmatched_media_ids'] = sorted(observed - _outcomes(state))
            raise ValueError('Flow showed more new outcomes than requested. Their job association is ambiguous.')
        cleared_ambiguity = state.pop('unmatched_media_ids', None) is not None
        previous_count = len(state['media']) + len(state['errors'])
        media = {item['id'] for item in state['media']}
        for outcome in snapshot['media']:
            media_id = outcome['id']
            if media_id and media_id not in baseline and media_id not in media:
                state['media'].append({'id': media_id})
                media.add(media_id)
        for outcome in snapshot['errors']:
            entry = {'id': outcome['id'], 'reason': outcome['reason']}
            if entry['id'] not in baseline and entry not in state['errors']:
                state['errors'].append(entry)
        if len(_outcomes(state)) == state['requested_count']:
            state['_unresolved'] = False
        return cleared_ambiguity or len(state['media']) + len(state['errors']) != previous_count

    @staticmethod
    def _record_agent_snapshot(state: dict, snapshot: dict, baseline: set[str]) -> bool:
        changed = False
        candidates = {
            item['scene']: (kind, item) for kind in ('media', 'errors') for item in state[kind]
        }
        for kind in ('media', 'errors'):
            for item in snapshot[kind]:
                if item['id'] in baseline:
                    continue
                tags = set(re.findall(r'(?<![\w-])MCP-SCENE-(\d{3})(?![\w-])', item.get('title', '')))
                if len(tags) != 1 or not 1 <= (scene := int(tags.pop())) <= state['requested_count']:
                    continue
                prior = candidates.get(scene)
                if prior and prior[0] == 'media':
                    if kind == 'media' and prior[1]['id'] != item['id']:
                        state['scene_conflict'] = scene
                        raise ValueError(f'Flow Agent returned ambiguous images for scene {scene}.')
                    continue
                if prior is None or kind == 'media':
                    entry = {'id': item['id'], 'scene': scene}
                    if kind == 'errors':
                        entry['reason'] = item['reason']
                    candidates[scene] = (kind, entry)
        if state.pop('scene_conflict', None) is not None:
            changed = True
        for kind in ('media', 'errors'):
            ordered = [item for item_kind, item in (candidates[key] for key in sorted(candidates)) if item_kind == kind]
            if ordered != state[kind]:
                state[kind] = ordered
                changed = True
        if len(candidates) == state['requested_count']:
            state['_unresolved'] = False
            changed = True
        return changed

    async def _download_agent(self, page: _Page, state: dict, directory: Path, *, explicit: bool) -> None:
        if (state.get('_unresolved') and not explicit) or state.get('scene_conflict'):
            return
        if not any('path' not in item for item in state['media']):
            return
        archive, entries = await page.download_collection(
            state['media'], directory, f"flow-{state['job_id']}-{len(state['media']):02d}",
        )
        if (set(entries) != {item['id'] for item in state['media']} or
                not archive.is_file() or not archive.resolve().is_relative_to(directory.resolve()) or
                not archive.stat().st_size):
            raise OSError('Flow Agent did not save a verified collection ZIP with every observed scene.')
        state['archive_path'] = str(archive)
        for item in state['media']:
            item.update(path=str(archive), archive_entry=entries[item['id']])
            item.pop('download_error', None)
        self._save(state)

    async def _download(self, page: _Page, state: dict, directory: Path, *, retry: bool) -> None:
        for index, item in enumerate(state['media'], 1):
            if 'path' in item or ('download_error' in item and not retry):
                continue
            try:
                path = await page.download(item['id'], directory, f"flow-{state['job_id']}-{index:02d}")
                if not path.is_file() or not path.resolve().is_relative_to(directory.resolve()) or not path.stat().st_size:
                    raise OSError('Flow did not save a nonempty original image inside the output directory.')
            except Exception as error:  # noqa: BLE001
                item['download_error'] = _reason(error)
            else:
                item['path'] = str(path)
                item.pop('download_error', None)
            self._save(state)

