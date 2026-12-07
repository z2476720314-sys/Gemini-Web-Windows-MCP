from subprocess import TimeoutExpired
from typing import Annotated

from pydantic import Field

from task_runtime import ACTIVE_JOBS, CHANGING, READ_ONLY


TaskId = Annotated[str, Field(pattern=r'^[0-9a-f]{32}$')]


def _project_snapshot(observation):
    row = {'project_id': observation['project_id']}
    if 'error' in observation:
        return {**row, 'error': observation['error']}
    changes = observation['status']
    return {**row, 'workspace': observation['path'], 'kind': observation['kind'], 'git': {
        'available': observation['git_dir'] is not None, 'head': observation['head'],
        'dirty': observation['dirty'], 'changes': changes[:50], 'truncated': len(changes) > 50,
    }}


def _verification(jobs, selected_ids):
    if selected_ids is not None:
        wanted = set(selected_ids)
        selected = [job for job in jobs if job['job_id'] in wanted]
        if len(selected) != len(wanted):
            raise ValueError('Use verification job IDs recorded for this task.')
    else:
        selected = jobs
    if not selected:
        status = 'not_run'
    elif selected_ids is None:
        status = 'not_selected'
    elif any(job['status'] == 'completed' and job['exit_code'] not in (0, None) for job in selected):
        status = 'failed'
    elif any(job['status'] in ACTIVE_JOBS for job in selected):
        status = 'pending'
    elif all(job['status'] == 'completed' and job['exit_code'] == 0 for job in selected):
        status = 'passed'
    else:
        status = 'incomplete'
    return {'status': status, 'jobs': selected[-12:], 'job_count': len(selected),
            'truncated': len(selected) > 12}


def register_agent_workflow(server, tasks, git_diff):
    @server.tool(annotations=CHANGING)
    def prepare_agent_task(
        summary: str | None = None, project_ids: list[str] | None = None, task_id: TaskId | None = None,
        multi_file: bool = False, carry_files: dict[str, list[str]] | None = None,
        request_id: str | None = None,
    ) -> dict:
        """Start or resume a task and collect its worktree and Git status in one call.

        Supply summary to start a task or task_id to resume. Omit both to look up an unfinished task.
        On retries of a new task, reuse the same request_id. This tool does not run a shell command.
        """
        if task_id and (summary is not None or project_ids is not None):
            raise ValueError('Use task_id alone to select an existing task.')
        if summary is not None:
            if project_ids is None:
                projects = tasks.registry.list_projects()
                if len(projects) != 1:
                    return {'status': 'choose_project', 'projects': projects}
                project_ids = [projects[0]['project_id']]
            task = tasks.start(summary, project_ids, multi_file, carry_files, request_id)
            view = tasks.resume(task_id=task['id'])
        else:
            if project_ids is not None and len(project_ids) != 1:
                raise ValueError('Provide one project ID or the existing task_id to resume.')
            if multi_file or carry_files is not None or request_id is not None:
                raise ValueError('Worktree and retry options require a new task summary.')
            view = tasks.resume(project_id=project_ids[0] if project_ids else None, task_id=task_id)
        task = view['task']
        if task is None:
            candidates = view['candidates']
            return {'status': 'choose_task' if candidates else 'no_task', 'candidates': candidates}

        return {'task_id': task['id'], 'status': task['status'], 'summary': task['summary'],
                'projects': [_project_snapshot(item) for item in view['workspace_status']]}

    @server.tool(annotations=READ_ONLY)
    def review_agent_task(task_id: TaskId, verification_jobs: list[str] | None = None) -> dict:
        """Read the saved task, tracked diff previews, Git status and actual verification job outcomes.

        Select real test or build job IDs in verification_jobs to classify their result. Without a selection,
        report recorded commands as evidence without claiming they were tests. This tool does not finish the task.
        """
        view = tasks.resume(task_id=task_id)
        task = view['task']
        observations = view['workspace_status']
        preview_limit = max(256, 8000 // max(1, len(observations)))
        projects = []
        for observation in observations:
            row = _project_snapshot(observation)
            if 'error' not in row and row['git']['available']:
                row['diff'] = {}
                for label, staged in (('staged', True), ('unstaged', False)):
                    try:
                        result = git_diff(staged=staged, task_id=task_id, project_id=row['project_id'])
                        text = result['diff']
                        row['diff'][label] = {'text': text[:preview_limit],
                                              'truncated': result['truncated'] or len(text) > preview_limit}
                    except (OSError, ValueError, RuntimeError, TimeoutExpired) as error:
                        row['diff'][label] = {'error': str(error)}
            projects.append(row)
        return {'task_id': task_id, 'status': task['status'], 'summary': task['summary'], 'projects': projects,
                'verification': _verification(task['jobs'], verification_jobs)}
