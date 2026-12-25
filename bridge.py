import argparse
import asyncio
import base64
import logging
import mimetypes
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, contextmanager, nullcontext
from pathlib import Path, PureWindowsPath
from threading import Event, Lock, Thread
from typing import Annotated, Literal
from urllib.parse import quote, urlsplit

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from mcp.types import BlobResourceContents, EmbeddedResource, ImageContent, TextContent
from pydantic import Field
from fastmcp.server.http import create_streamable_http_app
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.middleware import Middleware as ASGIMiddleware
from starlette.middleware.cors import CORSMiddleware
import uvicorn

from access_policy import AccessPolicy, initialize_access_file
from agent_workflow import register_agent_workflow
from bash_approval import BashApproval
from connector_oauth import OAUTH_PATHS, GeminiOAuthProvider, OAuthState
from desktop_tunnel import TunnelStatus, start_desktop_tunnel
from tailscale_tunnel import start_tailscale_funnel
from development_config import (DEVELOPMENT_INSTRUCTIONS, DevelopmentConfig, attach_mcp_providers, is_within,
                                load_development_config)
from jobs import JobManager, command_shells, is_pwsh
from local_file_ops import register_file_operations
from local_media import inspect_media
from project_tools import (PROTECTED, WORKSPACE_WRITE_LOCK, _git_repo_context, _parse_porcelain_v2,
                           _project_path, _run, register_project_tools)
from secret_redaction import SecretRedactionMiddleware
from snapshot_store import SnapshotStore, default_snapshot_directory, register_snapshot_tools
from task_runtime import TaskRuntime


VERSION = '0.3.19'
MAX_TEXT = 128 * 1024
PORT = 18768
CHROME_EXTENSION = 'chrome-extension://kngiafgkdnlkgmefdafaibkibegkcaef'
READ_ONLY = {'readOnlyHint': True, 'idempotentHint': True, 'openWorldHint': False}
MUTATING = {'readOnlyHint': False, 'destructiveHint': True, 'idempotentHint': False}
COMMAND_LOCK = Lock()
TASK_INSTRUCTIONS = (
    ' For managed coding work, use prepare_agent_task for task worktrees and Git state. '
    ' Select registered projects when prompted. Pass task_id to file, '
    'project and command tools and select project_id for any secondary project. '
    'In a new chat, resume_task reconciles Git and known jobs before work continues. Use review_agent_task with actual test job IDs to collect the result and Git diff. '
    'Record actual checks and leave merge or publication to the user. '
    'To continue after a tool-call limit or when the user says continue (继续), first call resume_task and follow '
    'the latest checkpoint next_step without repeating completed work. Call checkpoint_task after each verified '
    'milestone and before a long job or when ending a turn with unfinished work; put one concrete next action in '
    'next_step. Prefer read_files_batch, replace_text_blocks and one run_bash script per related step, and use '
    'job_status wait_seconds for long jobs to reduce tool calls.'
)


class Workspace:
    def __init__(self, root: Path, *, git_dir: Path | None = None, common_git_dir: Path | None = None,
                 protect_metadata: bool = False, protected_paths: tuple[Path, ...] = (),
                 protected_trees: tuple[tuple[Path, Path | None], ...] = ()):
        self.root = root.resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError('The workspace must be an existing directory.')
        self.git_dir = git_dir
        self.common_git_dir = common_git_dir
        self.protect_metadata = protect_metadata
        self.protected_paths = protected_paths
        self.protected_trees = protected_trees

    @staticmethod
    def relative_parts(name: str) -> tuple[str, ...]:
        relative = PureWindowsPath(name)
        if relative.anchor or '..' in relative.parts or any(
            any(char in part for char in ':<>"|?*\0') or part.endswith(('.', ' '))
            or re.fullmatch(r'(?:CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³])(?:\..*)?', part, re.I)
            for part in relative.parts
        ):
            raise ValueError('Use a normal path relative to the workspace.')
        return relative.parts

    def resolve(self, name: str) -> Path:
        parts = self.relative_parts(name)
        result = self.root.joinpath(*parts).resolve()
        if not is_within(result, self.root):
            raise ValueError('The path resolves outside the workspace.')
        if self.protect_metadata and any(part.casefold() in PROTECTED
                                         for part in (*parts, *result.relative_to(self.root).parts)):
            raise ValueError('Task file tools cannot access protected workspace metadata.')
        if self.is_protected(result):
            raise ValueError('This path is reserved for the local MCP service or its credentials.')
        return result

    def is_protected(self, path: Path) -> bool:
        return any(path.is_relative_to(private) for private in self.protected_paths) or any(
            path.is_relative_to(private) and (visible is None or not path.is_relative_to(visible))
            for private, visible in self.protected_trees
        )

    def list_directory(self, path: str = '.') -> list[str]:
        entries = self.resolve(path).iterdir()
        return sorted(entry.name + ('/' if entry.is_dir() else '') for entry in entries
                      if (not self.protect_metadata or entry.name.casefold() not in PROTECTED)
                      and not self.is_protected(entry))[:300]

    def read_file(self, path: str) -> str:
        with self.resolve(path).open('rb') as stream:
            data = stream.read(MAX_TEXT + 1)
        if len(data) > MAX_TEXT:
            raise ValueError('The UTF-8 file exceeds the 128 KiB tool limit.')
        return data.decode('utf-8-sig')

    def write_file(self, path: str, content: str, overwrite: bool = False) -> str:
        target = self.resolve(path)
        data = content.encode('utf-8')
        if len(data) > MAX_TEXT:
            raise ValueError('The UTF-8 content exceeds the 128 KiB tool limit.')
        if target.exists() and not overwrite:
            raise FileExistsError(path)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(data)
                stream.close()
                if overwrite:
                    temporary.replace(target)
                else:
                    temporary.rename(target)
            finally:
                stream.close()
                temporary.unlink(missing_ok=True)
        return f'Wrote {len(data)} UTF-8 bytes to {path}.'


def validate_bash_command(command: str) -> None:
    normalized = command.replace('\r\n', '\n')
    if not normalized.strip() or re.search(r'[\x00-\x08\x0b-\x1f\u202a-\u202e\u2066-\u2069]', normalized):
        raise ValueError('Provide a non-empty command without unsupported control characters.')


def bash_environment() -> dict[str, str]:
    environment = os.environ.copy()
    environment.pop('BASH_ENV', None)
    environment.pop('ENV', None)
    environment['PATH'] = os.pathsep.join((str(Path(sys.executable).parent), environment.get('PATH', '')))
    return environment


def read_connection_key(path: Path) -> str:
    try:
        with path.open('x', encoding='ascii') as stream:
            stream.write(secrets.token_hex(32))
    except FileExistsError:
        pass
    key = path.read_text(encoding='ascii').strip()
    if re.fullmatch(r'[0-9a-f]{64}', key) is None:
        raise ValueError('The local connection key file is invalid.')
    return key


def new_server(workspace: Workspace, bash: Path, *, unattended_bash: bool = False,
               development: DevelopmentConfig | None = None, task_home: Path | None = None,
               access_path: Path | None = None, secondary_shell: Path | None = None,
               job_receipt_db: Path | None = None, snapshot_store: SnapshotStore | None = None) -> FastMCP:
    use_pwsh = is_pwsh(bash)
    shells = command_shells(bash, secondary_shell)
    approval = (lambda *_: True) if use_pwsh or unattended_bash else BashApproval()
    transports = []
    snapshots = snapshot_store
    jobs = JobManager(workspace, bash, approve=approval, gate=COMMAND_LOCK,
                      validate_command=validate_bash_command, bash_environment=bash_environment,
                      secondary_shell=secondary_shell, receipt_db=job_receipt_db, snapshots=snapshots)
    tasks = None
    access = None

    def workspace_from_binding(binding):
        root = Path(binding['path'])
        if (root / '.git').is_file() and binding.get('git_dir') and binding.get('common_git_dir'):
            return Workspace(root, git_dir=Path(binding['git_dir']), common_git_dir=Path(binding['common_git_dir']),
                             protect_metadata=True)
        return Workspace(root, protect_metadata=True)

    if development is not None and task_home is not None:
        tasks = TaskRuntime(workspace, development.projects, task_home, workspace_from_binding)

    def workspace_for(task_id, project_id, *, write=False):
        if tasks is not None:
            return tasks.workspace_for(task_id, project_id, write=write)
        if task_id is not None or project_id is not None:
            raise ValueError('Task workspaces are not enabled.')
        return nullcontext(workspace)
    @asynccontextmanager
    async def lifespan(_server):
        async with AsyncExitStack() as cleanup:
            for active in transports:
                cleanup.push_async_callback(active.close)
            cleanup.push_async_callback(asyncio.to_thread, jobs.close)
            if tasks is not None:
                cleanup.push_async_callback(asyncio.to_thread, tasks.reconcile_before_close)
            yield {}

    instructions = DEVELOPMENT_INSTRUCTIONS + (TASK_INSTRUCTIONS if tasks is not None else '') if development is not None else None
    if 'bash' in shells and 'pwsh' in shells and not use_pwsh:
        instructions = (instructions or '') + (
            ' Prefer run_bash for commands. start_job defaults to Bash. Use run_pwsh or start_job with shell="pwsh" '
            'when you need PowerShell 7. Prefer native file tools for simple file operations.'
        )
    elif use_pwsh:
        instructions = (instructions or '') + ' Use PowerShell syntax with run_pwsh and the default start_job shell.'
    instructions = (instructions or '') + (
        ' Group related checks and deterministic changes in one script that stops when a prerequisite fails. '
        'Use one start_job for lengthy batches and keep its job_id. If a run tool returns a running job, '
        'follow that job without resubmitting its script. Use job_status with include_output=true to fetch status '
        'and output in one call. Use the previous next_cursor to read new output and avoid rapid polling.'
    )
    if development is not None and development.local_files:
        instructions = (instructions or '') + (
            ' For explicit local absolute paths, use list_local_directory, read_local_text and write_local_text. '
            'Use copy_local_file, move_local_file and rename_local_file to manage existing binary or text files. '
            'Use inspect_local_media for image OCR or PDF text. Use load_local_attachment for original file bytes. '
            'An MCP result may be handled differently from an attachment added by the user.'
        )
    server = FastMCP('Gemini Web Windows MCP', version=VERSION, strict_input_validation=True, lifespan=lifespan,
                     instructions=instructions)
    server.add_middleware(SecretRedactionMiddleware())
    if access_path is not None:
        providers = tuple(item.name for item in development.providers) if development else ()
        access = AccessPolicy(access_path, providers)
        server.add_middleware(access)

        @server.tool(annotations=READ_ONLY)
        def get_local_access() -> dict[str, bool]:
            """Show which local file and command tool permissions the owner has enabled."""
            return access.current_access()

    @server.tool(annotations=READ_ONLY)
    def list_directory(path: str = '.', task_id: str | None = None, project_id: str | None = None) -> list[str]:
        """List up to 300 entries in a task or default workspace directory."""
        with workspace_for(task_id, project_id) as selected:
            return selected.list_directory(path)

    @server.tool(annotations=READ_ONLY)
    def read_file(path: str, task_id: str | None = None, project_id: str | None = None) -> str:
        """Read a UTF-8 text file (maximum 128 KiB) from the selected workspace."""
        with workspace_for(task_id, project_id) as selected:
            return selected.read_file(path)

    @server.tool(annotations=MUTATING)
    def write_file(path: str, content: str, overwrite: bool = False, task_id: str | None = None,
                   project_id: str | None = None) -> str:
        """Write UTF-8 text in the workspace. Set overwrite explicitly for an existing file."""
        with workspace_for(task_id, project_id, write=True) as selected, WORKSPACE_WRITE_LOCK:
            return selected.write_file(path, content, overwrite)

    jobs.register(server, tasks)

    if development is not None:
        install = Path(__file__).resolve().parent
        state = task_home.parent.resolve() if task_home else (job_receipt_db.parent.resolve() if job_receipt_db else install / '.local')
        backup_dir = state / 'file-edit-backups' if task_home is not None or job_receipt_db is not None else None
        if snapshots is None and (task_home is not None or job_receipt_db is not None):
            snapshots = SnapshotStore(default_snapshot_directory())
            jobs.snapshots = snapshots
        if snapshots is not None:
            register_snapshot_tools(server, snapshots)
        absolute_workspace_for = None
        if development.local_files:
            protected = (development.desktop_identity, *(item.command for item in development.providers),
                         access_path, *(state / name for name in ('connection-key', 'development.toml', 'desktop-link.txt')))
            legacy = workspace.root if workspace.root != install and workspace.root.is_relative_to(install) else None
            state_dirs = (state, task_home.resolve()) if task_home else (state,)
            absolute_workspace_for = register_local_files(
                server, tuple(path.resolve() for path in protected if path is not None), state_dirs,
                (task_home / 'worktrees').resolve() if task_home else None, (install, legacy), tasks,
                backup_dir=backup_dir, snapshots=snapshots,
            )
        git_diff = register_project_tools(server, workspace, workspace_for, backup_dir=backup_dir,
                                         absolute_workspace_for=absolute_workspace_for, snapshots=snapshots)
        transports.extend(attach_mcp_providers(server, development))
        if tasks is not None and task_home is not None:
            tasks.register(server, jobs)
            register_agent_workflow(server, tasks, git_diff)
    return server


def register_local_files(server, protected_paths: tuple[Path, ...], state_dirs: tuple[Path, ...], worktrees: Path | None,
                         install: tuple[Path, Path | None], tasks, *, backup_dir: Path | None = None, snapshots=None):
    def select(path: str, *, write: bool = False) -> tuple[Workspace, str]:
        absolute = PureWindowsPath(path)
        if not absolute.is_absolute() or re.fullmatch(r'[A-Za-z]:', absolute.drive) is None:
            raise ValueError('Use an absolute Windows drive path such as E:/folder/file.txt.')
        parts = Workspace.relative_parts(str(PureWindowsPath(*absolute.parts[1:])))
        target = Path(absolute.anchor).joinpath(*parts).resolve()
        if re.fullmatch(r'[A-Za-z]:', target.drive) is None:
            raise ValueError('The path must resolve to a local Windows drive.')
        tree_policy = tuple((state, None if write else worktrees) for state in state_dirs)
        if write:
            tree_policy += (install,)
            if worktrees is not None:
                tree_policy += ((worktrees, None),)
        workspace = Workspace(Path(target.anchor), protected_paths=protected_paths, protected_trees=tree_policy)
        return workspace, str(target.relative_to(workspace.root))

    access_write = tasks.external_write if tasks is not None else lambda _path: nullcontext()

    @contextmanager
    def absolute_workspace_for(path: str, *, write: bool = False):
        workspace, relative = select(path, write=write)
        with access_write(workspace.resolve(relative)) if write else nullcontext():
            yield workspace, relative

    register_file_operations(server, select, access_write, WORKSPACE_WRITE_LOCK, backup_dir=backup_dir,
                             snapshots=snapshots)

    @server.tool(annotations=READ_ONLY)
    def list_local_directory(path: str | None = None) -> list[str]:
        """List Windows drives if path is omitted, otherwise list an absolute local directory."""
        if path is None:
            return os.listdrives()
        workspace, relative = select(path)
        return workspace.list_directory(relative)

    @server.tool(annotations=READ_ONLY)
    def read_local_text(path: str) -> str:
        """Read up to 128 KiB of UTF-8 text at an absolute Windows path."""
        workspace, relative = select(path)
        return workspace.read_file(relative)

    @server.tool(annotations=MUTATING)
    def write_local_text(path: str, content: str, overwrite: bool = False) -> str:
        """Write up to 128 KiB of UTF-8 text at a local absolute path. Existing files need overwrite=true."""
        workspace, relative = select(path, write=True)
        target = workspace.resolve(relative)
        scope = tasks.external_write(target) if tasks is not None else nullcontext()
        with scope, WORKSPACE_WRITE_LOCK:
            return workspace.write_file(str(target.relative_to(workspace.root)), content, overwrite)

    @server.tool(annotations=READ_ONLY)
    async def inspect_local_media(path: str, start_page: Annotated[int, Field(ge=1)] = 1,
                                  page_count: Annotated[int, Field(ge=1, le=4)] = 1,
                                  language: str | None = None) -> dict:
        """Read a local PDF's text page by page or recognize text in a local image using Windows OCR."""
        workspace, relative = select(path)
        target = workspace.resolve(relative)
        if not target.is_file():
            raise ValueError('Select a local image or PDF file.')
        try:
            return await inspect_media(target, start_page, page_count, language)
        except ImportError as error:
            raise ToolError('The local PDF and Windows OCR dependencies are missing.') from error

    @server.tool(annotations=READ_ONLY)
    def load_local_attachment(path: str) -> ToolResult:
        """Return a local file's bytes in the MCP result for use in the current chat."""
        workspace, relative = select(path)
        target = workspace.resolve(relative)
        if not target.is_file():
            raise ValueError('Select a file to load as an attachment.')
        data = target.read_bytes()
        mime_type = mimetypes.guess_type(target.name)[0] or 'application/octet-stream'
        encoded = base64.b64encode(data).decode('ascii')
        image_types = {'image/png', 'image/jpeg', 'image/gif', 'image/webp'}
        if mime_type in image_types:
            attachment: ImageContent | EmbeddedResource = ImageContent(data=encoded, mime_type=mime_type)
        else:
            attachment = EmbeddedResource(resource=BlobResourceContents(
                uri=f'mcp://local-files/{quote(target.name)}', mime_type=mime_type, blob=encoded,
            ))
        return ToolResult(content=[TextContent(text=f'{target.name} ({mime_type}, {len(data)} bytes)'), attachment])

    return absolute_workspace_for


def find_git_bash() -> Path:
    candidates = [Path(os.environ['GIT_BASH_EXE'])] if 'GIT_BASH_EXE' in os.environ else []
    git = shutil.which('git.exe')
    if git:
        resolved = Path(git).resolve()
        candidates.extend((resolved.parent.parent / 'bin' / 'bash.exe',
                           resolved.parent.parent.parent / 'bin' / 'bash.exe'))
    for variable in ('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA'):
        if location := os.environ.get(variable):
            candidates.append(Path(location) / 'Git' / 'bin' / 'bash.exe')
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise FileNotFoundError('Git Bash not found. Install Git for Windows or set GIT_BASH_EXE.')


def find_pwsh() -> Path:
    installed = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'PowerShell' / '7' / 'pwsh.exe'
    executable = Path(os.environ.get('GEMINI_MCP_PWSH_EXE') or shutil.which('pwsh.exe') or installed)
    if not executable.is_absolute() or not is_pwsh(executable) or not executable.is_file():
        raise FileNotFoundError('PowerShell 7 (pwsh.exe) is required for the command tools.')
    result = subprocess.run([str(executable), '--version'], check=True, capture_output=True, timeout=10,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    if not result.stdout.startswith(b'PowerShell 7.'):
        raise ValueError('The configured pwsh.exe must be PowerShell 7.')
    return executable.resolve(strict=True)


def find_msys_bash() -> Path | None:
    configured = os.environ.get('GEMINI_MCP_MSYS2_BASH')
    default = Path(os.environ.get('SystemDrive', 'C:') + '/msys64/usr/bin/bash.exe')
    executable = Path(configured) if configured else default
    if (executable.is_absolute() and executable.name.casefold() == 'bash.exe' and executable.is_file()
            and executable.with_name('msys-2.0.dll').is_file()):
        return executable.resolve(strict=True)
    if configured:
        raise FileNotFoundError('GEMINI_MCP_MSYS2_BASH must point to an installed MSYS2 bash.exe.')
    return None


def find_preferred_bash() -> Path | None:
    if msys := find_msys_bash():
        return msys
    try:
        return find_git_bash()
    except FileNotFoundError:
        return None


def http_app(server: FastMCP, key: str, port: int, *, desktop_tunnel: bool = False,
             oauth: GeminiOAuthProvider | None = None, tunnel_status: TunnelStatus | None = None,
             public_host: str | None = None):
    legacy_hosts = [f'127.0.0.1:{port}'] + ([public_host] if public_host else [])
    legacy = server.http_app(
        path=f'/{key}/mcp', transport='streamable-http', stateless_http=True, json_response=desktop_tunnel,
        host_origin_protection=True, allowed_hosts=legacy_hosts, allowed_origins=[CHROME_EXTENSION],
        middleware=[ASGIMiddleware(
            CORSMiddleware, allow_origins=[CHROME_EXTENSION], allow_methods=['GET', 'POST', 'DELETE'],
            allow_headers=['Content-Type', 'Mcp-Protocol-Version', 'Mcp-Session-Id', 'Last-Event-ID'],
            expose_headers=['Mcp-Protocol-Version', 'Mcp-Session-Id'],
        )],
    )

    secured = None
    if oauth is not None:
        public_host = oauth.base_url.host
        secured = create_streamable_http_app(
            server, '/mcp', auth=oauth, json_response=True, stateless_http=True,
            host_origin_protection=True, allowed_hosts=[f'127.0.0.1:{port}', public_host] if public_host else None,
            allowed_origins=[str(oauth.base_url).rstrip('/')],
        )

    @asynccontextmanager
    async def lifespan(_app):
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(legacy.router.lifespan_context(legacy))
            if secured is not None:
                await stack.enter_async_context(secured.router.lifespan_context(secured))
            yield

    lifecycle = Starlette(lifespan=lifespan)

    async def dispatch(scope, receive, send):
        if scope['type'] == 'lifespan':
            return await lifecycle(scope, receive, send)
        if scope['type'] == 'http' and scope['path'] == '/healthz' and scope['method'] in ('GET', 'HEAD'):
            body = {'status': 'ready'}
            if tunnel_status is not None:
                body['tunnel'] = tunnel_status.state
            return await JSONResponse(body)(scope, receive, send)
        app = secured if secured is not None and scope.get('path') in OAUTH_PATHS else legacy
        return await app(scope, receive, send)

    return dispatch


def _read_desktop_origin(link_file: Path, key: str) -> str | None:
    try:
        if not link_file.is_file():
            return None
        parts = urlsplit(link_file.read_text(encoding='ascii').strip())
    except (OSError, UnicodeError):
        return None
    if (parts.scheme != 'https' or not parts.hostname or parts.username or parts.password
            or parts.path != f'/{key}/mcp' or parts.query or parts.fragment):
        return None
    return f'https://{parts.netloc}'


@contextmanager
def desktop_state_lock(state: Path):
    import msvcrt

    with (state / 'desktop.lock').open('a+b') as guard:
        guard.seek(0)
        try:
            msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise RuntimeError('A desktop MCP is already running with this state.') from None
        try:
            yield
        finally:
            guard.seek(0)
            msvcrt.locking(guard.fileno(), msvcrt.LK_UNLCK, 1)


def serve(workspace: Workspace, bash: Path, state: Path, port: int, *, unattended_bash: bool = False,
          stop_file: Path | None = None, secondary_shell: Path | None = None) -> None:
    state = state.resolve()
    if is_within(state, workspace.root) or is_within(Path(__file__).resolve(), workspace.root):
        raise ValueError('Select a workspace outside the service files and connection key.')
    with ExitStack() as lifetime:
        listener = lifetime.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind(('127.0.0.1', port))
        state.mkdir(parents=True, exist_ok=True)
        lifetime.enter_context(desktop_state_lock(state))
        if stop_file is not None:
            stop_file.unlink(missing_ok=True)
        development = load_development_config(state / 'development.toml', workspace.root)
        key = read_connection_key(state / 'connection-key')
        access_path = state / 'access.toml'
        initialize_access_file(access_path)
        server = new_server(workspace, bash, unattended_bash=unattended_bash, development=development,
                            task_home=state / 'agent-tasks', access_path=access_path, secondary_shell=secondary_shell,
                            job_receipt_db=state / 'job-receipts.sqlite3')
        oauth = None
        tunnel_status = None
        public_host = None
        tunnel_enabled = development.desktop_identity is not None or development.desktop_provider == 'tailscale'
        if tunnel_enabled:
            tunnel_status = TunnelStatus()
            link_file = state / 'desktop-link.txt'
            if development.desktop_identity is not None and link_file.exists() and link_file.samefile(development.desktop_identity):
                raise ValueError('Desktop link file and SSH identity must be separate.')
            oauth_state = OAuthState(state / 'connector-oauth.sqlite3')
            link_lock = Lock()
            saved_origin = [None]

            def save_link(origin: str) -> None:
                with link_lock:
                    if saved_origin[0] == origin:
                        return
                    staging = None
                    try:
                        with tempfile.NamedTemporaryFile(dir=state, delete=False) as stream:
                            staging = Path(stream.name)
                            stream.write(f'{origin}/{key}/mcp'.encode('ascii'))
                        staging.replace(link_file)
                        staging = None
                    finally:
                        if staging is not None:
                            staging.unlink(missing_ok=True)
                    saved_origin[0] = origin
                print(f'Gemini desktop MCP URL saved in: {link_file}', flush=True)

            if development.desktop_provider == 'tailscale':
                tunnel_url = lifetime.enter_context(
                    start_tailscale_funnel(port, status=tunnel_status, on_ready=save_link)
                )
            else:
                tunnel_url = lifetime.enter_context(
                    start_desktop_tunnel(port, state, development.desktop_identity, status=tunnel_status,
                                         on_ready=save_link)
                )
            if tunnel_url is not None:
                save_link(tunnel_url)
            stable_url = tunnel_url or _read_desktop_origin(link_file, key)
            if stable_url is not None:
                public_host = urlsplit(stable_url).hostname
                oauth = GeminiOAuthProvider(stable_url, oauth_state)
            else:
                print('Gemini desktop OAuth is waiting for the stable tunnel; the local MCP URL is ready.',
                      flush=True)
        print(f'Workspace: {workspace.root}', flush=True)
        if stop_file is None:
            print(f'MCP URL: http://127.0.0.1:{port}/{key}/mcp', flush=True)
        app = http_app(server, key, port, desktop_tunnel=tunnel_enabled,
                       oauth=oauth, tunnel_status=tunnel_status, public_host=public_host)
        host = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, access_log=False))
        if stop_file is not None:
            stopping = Event()
            lifetime.callback(stopping.set)

            def wait_for_stop():
                while not stopping.wait(.25):
                    if stop_file.exists():
                        stop_file.unlink(missing_ok=True)
                        host.should_exit = True
                        return

            Thread(target=wait_for_stop, daemon=True).start()
        host.run(sockets=[listener])


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='Local Gemini Web MCP for Windows')
    parser.add_argument('workspace', type=Path)
    parser.add_argument('--state', type=Path, default=Path(__file__).parent / '.local')
    parser.add_argument('--port', type=int, default=PORT, metavar='1024-65535')
    parser.add_argument('--stop-file', type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument('--background', action='store_true', help='Log to the state directory and accept its stop request')
    parser.add_argument('--unattended-bash', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--version', action='version', version=VERSION)
    return parser


if __name__ == '__main__':
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    parser = build_arg_parser()
    argv = parser.parse_args()
    if not 1024 <= argv.port <= 65535:
        parser.error('--port must be between 1024 and 65535')
    stop_file = argv.stop_file
    if argv.background:
        argv.state.mkdir(parents=True, exist_ok=True)
        log = (argv.state / 'bridge.log').open('a', encoding='utf-8', buffering=1)
        sys.stdout = sys.stderr = log
        logging.basicConfig(stream=log, level=logging.INFO)
        stop_file = stop_file or argv.state / 'stop-desktop.request'
    bash, pwsh = find_preferred_bash(), find_pwsh()
    serve(Workspace(argv.workspace), bash or pwsh, argv.state, argv.port, unattended_bash=True,
          stop_file=stop_file, secondary_shell=pwsh if bash else None)
