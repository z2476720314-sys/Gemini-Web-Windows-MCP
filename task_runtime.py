from contextlib import contextmanager
from pathlib import Path
from threading import RLock

from development_config import is_within
from project_registry import ProjectRegistry, WorktreePreparationError, tree_key
from task_store import TaskStore


READ_ONLY = {'readOnlyHint': True, 'idempotentHint': True, 'openWorldHint': False}
CHANGING = {'readOnlyHint': False, 'destructiveHint': False, 'idempotentHint': False}
ACTIVE_JOBS = ('running', 'stopping')


class TaskRuntime:
    def __init__(self, workspace, projects, home: Path, make_workspace):
        self.default_workspace = workspace
        self.projects = {name: path.resolve(strict=True) for name, path in (projects or {'default': workspace.root}).items()}
        roots = {*self.projects.values(), workspace.root}
        home = home.resolve()
        if any(is_within(home, root) or is_within(root, home) for root in roots):
            raise ValueError('Agent task state and registered projects must be outside each other.')
        home.mkdir(parents=True, exist_ok=True)
        self.worktree_dir = home / 'worktrees'
        self.registry = ProjectRegistry(self.projects, self.worktree_dir)
        self.store = TaskStore(home / 'tasks.sqlite3')
        for task_id in self.store.preparing_ids():
            retained = sorted(str(path) for path in self.worktree_dir.glob(f'{task_id}-*'))
            summary = 'Service stopped before workspace preparation finished. Start a new request to try again.'
            if retained:
                summary += ' Retained worktrees: ' + ', '.join(retained)
            self.store.finish_task(task_id, 'failed', summary=summary[:2000])
        self.make_workspace = make_workspace
        self.default_tree = tree_key(workspace.root)
        self.requires_isolation = {name for name, root in self.projects.items()
                                   if any(root != other and (is_within(root, other) or is_within(other, root))
                                          for other in roots)}
        self.overlapping_default_trees = {
            tree_key(root) for root in roots if is_within(root, workspace.root) or is_within(workspace.root, root)
        }
        self.guard = RLock()
        self.writes: dict[str, int] = {}
        self.job_tasks: dict[str, str] = {}
        self.job_trees: dict[str, str] = {}
        self.jobs = None
        self._task_ended_callbacks: list = []

    def on_task_ended(self, callback) -> None:
        self._task_ended_callbacks.append(callback)

    def start(self, summary, project_ids, multi_file=False, carry_files=None, request_id=None):
        carry_files = {key: sorted(set(values)) for key, values in (carry_files or {}).items()}
        if not project_ids or any(project not in self.projects for project in project_ids):
            raise ValueError('Select one or more project IDs from list_projects.')
        if any(project not in project_ids for project in carry_files):
            raise ValueError('Carry files may only be specified for selected projects.')
        with self.guard:
            task = self.store.create_task(summary, project_ids, request_id=request_id,
                                          request_options={'multi_file': multi_file, 'carry_files': carry_files})
            fresh = task.pop('created_now')
            if not fresh:
                return task
            bindings = []
            try:
                for project in project_ids:
                    binding = self.registry.prepare(project, task['id'], multi_file=multi_file or project in self.requires_isolation,
                                                    carry_paths=carry_files.get(project, ()))
                    bindings.append(binding)
                    if self.writes.get(binding['tree_key'], 0) or self._running_in(binding['tree_key']):
                        raise ValueError('A command or write is still running in the selected worktree.')
                return self.store.activate_task(task['id'], bindings)
            except Exception as error:
                retained = [error.retained_path] if isinstance(error, WorktreePreparationError) else []
                for binding in reversed(bindings):
                    if binding['kind'] != 'worktree':
                        continue
                    try:
                        removed = self.registry.rollback(binding)
                    except (OSError, RuntimeError, ValueError):
                        removed = False
                    if not removed:
                        retained.append(binding['path'])
                message = 'Workspace preparation failed.'
                if retained:
                    message += ' Worktrees with retained changes: ' + ', '.join(retained)
                self.store.finish_task(task['id'], 'failed', summary=message[:2000])
                raise

    @contextmanager
    def external_write(self, path: Path):
        with self.guard:
            for root in {*self.projects.values(), self.default_workspace.root}:
                if path.is_relative_to(root) and self.store.writer_for(tree_key(root)) is not None:
                    raise ValueError('A task owns this worktree. Use its task_id with write_file.')
            yield

    @contextmanager
    def workspace_for(self, task_id, project_id, *, write=False):
        with self.guard:
            if task_id is None:
                if project_id is not None:
                    raise ValueError('Select the project in a task before using project_id.')
                workspace = self.default_workspace
                key = self.default_tree
                if write and any(self.store.writer_for(tree) is not None for tree in self.overlapping_default_trees):
                    raise ValueError('A task owns this worktree. Pass its task_id when writing.')
            else:
                task = self.store.get_task(task_id)
                selected = project_id or task['primary_project_id']
                binding = next((item for item in task['bindings'] if item['project_id'] == selected), None)
                if binding is None:
                    raise ValueError('The project is not bound to this task.')
                self.registry.bound_path(binding)
                if binding['kind'] == 'direct' and selected in self.requires_isolation and write:
                    raise ValueError('The project now overlaps another registered workspace and needs isolation.')
                workspace = self.make_workspace(binding)
                key = binding['tree_key']
                if write and (task['status'] != 'active' or self.store.writer_for(key) != task_id):
                    raise ValueError('This task no longer has write access to the worktree.')
            if write:
                self.writes[key] = self.writes.get(key, 0) + 1
        try:
            yield workspace
        finally:
            if write:
                with self.guard:
                    if self.writes[key] == 1:
                        del self.writes[key]
                    else:
                        self.writes[key] -= 1

    def record_job(self, task_id, project_id, workspace, job):
        with self.guard:
            key = tree_key(workspace.root)
            if task_id is not None:
                selected = project_id or self.store.get_task(task_id)['primary_project_id']
                self.store.record_job(task_id, selected, job)
                self.job_tasks[job['job_id']] = task_id
            self.job_trees[job['job_id']] = key

    def update_job(self, job):
        with self.guard:
            task_id = self.job_tasks.get(job['job_id'])
            if task_id is not None:
                self.store.update_job(task_id, job['job_id'], job)
            if job['status'] not in ACTIVE_JOBS:
                self.job_trees.pop(job['job_id'], None)
                self.job_tasks.pop(job['job_id'], None)

    def _running_in(self, key):
        for job_id, job_tree in tuple(self.job_trees.items()):
            if job_tree != key:
                continue
            try:
                status = self.jobs.job_status(job_id)
            except ValueError:
                self.job_trees.pop(job_id, None)
                continue
            if status['status'] in ACTIVE_JOBS:
                return True
            self.update_job(status)
        return False

    def _refresh_jobs(self, task):
        for job in task['jobs']:
            if job['status'] not in ACTIVE_JOBS:
                continue
            try:
                status = self.jobs.job_status(job['job_id'])
            except ValueError:
                status = {**job, 'status': 'interrupted', 'exit_code': None}
            if job['job_id'] in self.job_tasks:
                self.update_job(status)
            else:
                self.store.update_job(task['id'], job['job_id'], status)
        return self.store.get_task(task['id'])

    def _task_view(self, task_id):
        with self.guard:
            task = self._refresh_jobs(self.store.get_task(task_id))
            observed = []
            for binding in task['bindings']:
                try:
                    observed.append(self.registry.inspect(binding))
                except (OSError, RuntimeError, ValueError) as error:
                    observed.append({'project_id': binding['project_id'], 'error': str(error)})
            return {'task': task, 'workspace_status': observed}

    def resume(self, project_id=None, task_id=None):
        if task_id:
            if project_id is not None and project_id not in self.store.get_task(task_id)['project_ids']:
                raise ValueError('The selected task is not bound to that project.')
            return self._task_view(task_id)
        if project_id is not None and project_id not in self.projects:
            raise ValueError('Select a registered project from list_projects.')
        candidates = {}
        for project in [project_id] if project_id is not None else self.projects:
            for task in self.store.open_for_project(project):
                candidates.setdefault(task['id'], {key: task[key] for key in ('id', 'summary', 'status', 'project_ids')})
        if len(candidates) == 1:
            return self._task_view(next(iter(candidates)))
        return {'task': None, 'candidates': list(candidates.values())}

    def finish(self, task_id, status, summary, verification_jobs=()):
        with self.guard:
            task = self._refresh_jobs(self.store.get_task(task_id))
            if any(self.writes.get(binding['tree_key']) for binding in task['bindings']) or any(
                job['status'] in ACTIVE_JOBS for job in task['jobs']
            ):
                raise ValueError('Wait for the task commands to finish or stop them before ending the task.')
            passed = {job['job_id'] for job in task['jobs'] if job['status'] == 'completed' and job['exit_code'] == 0}
            if not set(verification_jobs).issubset(passed):
                raise ValueError('Only recorded completed jobs with exit code 0 may be cited as passed checks.')
            view = self._task_view(task_id)
            if status == 'awaiting_review' and any('error' in observation for observation in view['workspace_status']):
                raise ValueError('The task workspaces could not all be reconciled for review.')
            view['task'] = self.store.finish_task(task_id, status, summary=summary)
            view['verified_jobs'] = list(dict.fromkeys(verification_jobs))
            callbacks = tuple(self._task_ended_callbacks)
        for callback in callbacks:
            try:
                callback(task_id)
            except Exception:
                pass
        return view

    def reconcile_before_close(self):
        with self.guard:
            for task_id in dict.fromkeys(self.job_tasks.values()):
                self._refresh_jobs(self.store.get_task(task_id))

    def register(self, server, jobs):
        self.jobs = jobs

        @server.tool(annotations=READ_ONLY)
        def list_projects() -> list[dict]:
            """List project roots approved by the local owner."""
            return self.registry.list_projects()

        @server.tool(annotations=CHANGING)
        def start_task(summary: str, project_ids: list[str], multi_file: bool = False,
                       carry_files: dict[str, list[str]] | None = None, request_id: str | None = None) -> dict:
            """Bind approved projects and claim their task worktrees. Reuse request_id when retrying a start."""
            return self.start(summary, project_ids, multi_file, carry_files, request_id)

        @server.tool(annotations=READ_ONLY)
        def get_task(task_id: str) -> dict:
            """Read a saved task and reconcile its current Git state and known backend jobs."""
            return self._task_view(task_id)

        @server.tool(annotations=READ_ONLY)
        def resume_task(project_id: str | None = None, task_id: str | None = None) -> dict:
            """Find the one unfinished task with its checkpoints, next_step, Git state and known jobs.
            Call this first when the user says continue or a turn was cut off by a tool-call limit."""
            return self.resume(project_id, task_id)

        @server.tool(annotations=CHANGING)
        def checkpoint_task(task_id: str, note: str, next_step: str, checks: list[str] | None = None) -> dict:
            """Save a concise task checkpoint and actual verification results without chat history or credentials.
            Call after each verified milestone, before a long job, or before a turn may be cut off;
            next_step must be one concrete next action."""
            return self.store.checkpoint(task_id, note, next_step, checks=list(checks or ()))

        @server.tool(annotations=CHANGING)
        def finish_task(task_id: str, summary: str, verification_jobs: list[str] | None = None) -> dict:
            """Release the task's write claims for review while keeping its worktree and checkpoint records."""
            return self.finish(task_id, 'awaiting_review', summary, verification_jobs or ())

        @server.tool(annotations=CHANGING)
        def cancel_task(task_id: str, summary: str = '') -> dict:
            """End the task's write ownership after its commands stop, keeping the task record and worktree."""
            return self.finish(task_id, 'canceled', summary)
