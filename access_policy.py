import stat
import tomllib
from pathlib import Path

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware

from development_config import SERENA_TOOLS

_PERMISSIONS = ('file_read', 'file_write', 'commands')
_READ_TOOLS = frozenset({
    'list_directory', 'read_file', 'project_info', 'read_lines', 'search_code', 'git_diff',
    'list_local_directory', 'read_local_text', 'load_local_attachment', 'inspect_local_media',
    'list_projects', 'get_task', 'resume_task', 'read_skill', 'search_skills', 'list_skills',
    'task_serena', 'read_job_output', 'read_files_batch', 'review_agent_task',
    *(f'serena_{name}' for name in SERENA_TOOLS),
})
_WRITE_TOOLS = frozenset({
    'write_file', 'write_local_text', 'apply_patch', 'rename_local_file',
    'checkpoint_task', 'finish_task', 'cancel_task',
})
_READ_WRITE_TOOLS = frozenset({'copy_local_file', 'move_local_file', 'start_task', 'prepare_agent_task'})
_COMMAND_TOOLS = frozenset({'run_bash', 'run_pwsh', 'start_job'})
_JOB_LIFECYCLE_TOOLS = frozenset({'list_jobs', 'job_status', 'stop_job'})


def initialize_access_file(path: Path) -> None:
    """Create defaults on first launch while preserving any owner-edited file."""
    try:
        with path.open('x', encoding='utf-8') as stream:
            stream.write('[access]\n' + ''.join(f'{name} = true\n' for name in _PERMISSIONS))
    except FileExistsError:
        pass


class AccessPolicy(Middleware):
    """Check the owner's current permissions for each guarded MCP tool call."""

    def __init__(self, path: Path, provider_names: tuple[str, ...] = ()) -> None:
        self.path = path
        self.provider_prefixes = tuple(f'{name}_' for name in provider_names)

    def current_access(self) -> dict[str, bool]:
        try:
            entry = self.path.lstat()
            if not stat.S_ISREG(entry.st_mode) or getattr(entry, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return dict.fromkeys(_PERMISSIONS, False)
            settings = tomllib.loads(self.path.read_text(encoding='utf-8-sig')).get('access')
        except (OSError, UnicodeError, tomllib.TOMLDecodeError):
            settings = None
        if isinstance(settings, dict) and all(isinstance(settings.get(name), bool) for name in _PERMISSIONS):
            return {name: settings[name] for name in _PERMISSIONS}
        return dict.fromkeys(_PERMISSIONS, False)

    def required_permissions(self, name: str, arguments: dict | None = None) -> tuple[str, ...]:
        # Existing jobs must remain observable and stoppable after revocation.
        if name == 'replace_text_block':
            if (arguments or {}).get('preview', True) is True:
                return ('file_read',)
            return ('file_read', 'file_write')
        if name in ('flow_generate', 'flow_agent_images', 'flow_retry_download'):
            return _PERMISSIONS
        if name == 'flow_wait':
            return ('file_read',)
        if name == 'job_status' and arguments and (arguments.get('include_output') or arguments.get('cursor') is not None):
            return ('file_read',)
        if name in _JOB_LIFECYCLE_TOOLS:
            return ()
        if name.startswith(self.provider_prefixes):
            return _PERMISSIONS
        if name in _READ_TOOLS:
            return ('file_read',)
        if name in _WRITE_TOOLS:
            return ('file_write',)
        if name in _READ_WRITE_TOOLS:
            return ('file_read', 'file_write')
        if name in _COMMAND_TOOLS:
            return ('commands',)
        if name.startswith('serena_'):
            return _PERMISSIONS
        return ()

    async def on_call_tool(self, context, call_next):
        name = context.message.name
        required = self.required_permissions(name, context.message.arguments)
        if required:
            access = self.current_access()
            disabled = [permission for permission in required if not access[permission]]
            if disabled:
                raise ToolError(f'Local access denied for {name}: {", ".join(disabled)} disabled in access.toml.')
        return await call_next(context)
