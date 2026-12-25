import logging
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from urllib.parse import urlsplit

from fastmcp import Client
from fastmcp.client.transports import StdioTransport, StreamableHttpTransport
from fastmcp.server.providers.proxy import ProxyProvider
from fastmcp.server.transforms import Transform


LOGGER = logging.getLogger(__name__)


DEVELOPMENT_INSTRUCTIONS = (
    'This connected app works on the authorized local Windows development workspace. '
    'Prefer native file tools for small changes: list_directory, read_lines, read_files_batch, '
    'search_code, glob_files, replace_text_block(s), apply_patch, git_status, git_diff. '
    'Use run_bash, run_pwsh or start_job for commands, and stop on the first failed step. '
    'For multi-step coding work, use prepare_agent_task to get a task worktree and pass its task_id '
    'to file, project and command tools.'
)


@dataclass(frozen=True)
class McpSource:
    name: str
    tools: tuple[str, ...]
    command: Path | None = None
    args: tuple[str, ...] = ()
    url: str | None = None
    env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class DevelopmentConfig:
    providers: tuple[McpSource, ...] = ()
    desktop_identity: Path | None = None
    projects: dict[str, Path] = field(default_factory=dict)
    local_files: bool = False
    desktop_provider: str | None = None


def is_within(path: PurePath, root: PurePath) -> bool:
    return path.parts[:len(root.parts)] == root.parts


def _host_path(base: Path, workspace: Path, value: str, description: str) -> Path:
    path = (base / value).resolve()
    if is_within(path, workspace):
        raise ValueError(f'{description} must be outside the workspace.')
    return path


_CHROME_ATTACH_FLAGS = {'--browserurl', '--browser-url', '-u', '--wsendpoint', '--ws-endpoint', '-w',
                        '--autoconnect', '--auto-connect', '--cdp-endpoint'}
_CHROME_DISPLAY_FLAGS = {'--headless', '--no-headless'}


def _argument_names(args) -> set[str]:
    return {arg.partition('=')[0].casefold() for arg in args if arg.startswith('-')}


def load_development_config(path: Path, workspace: Path) -> DevelopmentConfig:
    workspace = workspace.resolve(strict=True)
    config_path = _host_path(path.absolute().parent, workspace, path.name, 'Development configuration')
    if not config_path.exists():
        return DevelopmentConfig()
    with config_path.open('rb') as stream:
        document = tomllib.load(stream)
    base = config_path.parent

    providers = []
    for entry in document.get('mcp', []):
        name = entry['name']
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,47}', name) or any(item.name == name for item in providers):
            raise ValueError(f'Invalid or duplicate MCP provider name {name!r}.')
        tools = entry.get('tools')
        if not isinstance(tools, list) or not tools or any(not isinstance(item, str) or not item for item in tools):
            raise ValueError(f'MCP provider {name!r} requires an explicit tools list.')
        url = entry.get('url')
        command = entry.get('command')
        if bool(url) == bool(command):
            raise ValueError(f'MCP provider {name!r} requires one of command or url.')
        if url:
            parsed = urlsplit(url)
            if parsed.scheme not in ('http', 'https') or parsed.hostname not in ('127.0.0.1', '::1', 'localhost') or (
                parsed.username is not None or parsed.password is not None or parsed.fragment
            ):
                raise ValueError('Existing MCP HTTP servers must use an HTTP(S) loopback URL.')
            providers.append(McpSource(name, tuple(tools), url=url))
        else:
            executable = _host_path(base, workspace, command, 'MCP executable')
            args = entry.get('args', [])
            env_vars = entry.get('env_vars', [])
            if any(not isinstance(values, list) or any(not isinstance(value, str) for value in values)
                   for values in (args, env_vars)):
                raise ValueError(f'MCP provider {name!r} requires string arrays for args and env_vars.')
            environment = {key: os.environ[key] for key in env_vars if key in os.environ}
            providers.append(McpSource(name, tuple(tools), executable,
                                       tuple(arg.replace('{workspace}', str(workspace)) for arg in args), env=environment))

    for item in providers:
        if item.command is not None and not item.command.is_file():
            raise ValueError(f'The configured MCP executable for {item.name!r} does not exist.')
    desktop = document.get('desktop', {})
    if not isinstance(desktop, dict):
        raise ValueError('Use a [desktop] table for the desktop tunnel settings.')
    provider = desktop.get('provider')
    identity = desktop.get('identity')
    if provider is None:
        provider = 'tunnl' if identity else None
    elif provider not in ('tunnl', 'tailscale'):
        raise ValueError("Use 'tunnl' or 'tailscale' for [desktop].provider.")
    desktop_identity = _host_path(base, workspace, identity, 'Desktop tunnel identity') if identity else None
    if desktop_identity is not None and not desktop_identity.is_file():
        raise ValueError('The configured desktop tunnel identity does not exist.')
    if provider == 'tunnl' and desktop_identity is None:
        raise ValueError('The tunnl desktop tunnel requires [desktop].identity.')
    projects = {}
    service_files = Path(__file__).resolve().parent
    protected_paths = (base, service_files, desktop_identity, *(item.command for item in providers))
    for identifier, location in document.get('projects', {}).items():
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,47}', identifier) or not isinstance(location, str):
            raise ValueError('Use short project IDs and local directory paths under [projects].')
        project = (base / location).resolve(strict=True)
        if (not project.is_dir() or is_within(project, base)
                or any(path is not None and is_within(path, project) for path in protected_paths)):
            raise ValueError(f'Project {identifier!r} must be a directory outside the MCP service files, state and credentials.')
        projects[identifier] = project
    local_files = document.get('local_files', {})
    if not isinstance(local_files, dict) or not isinstance(local_files.get('enabled', False), bool):
        raise ValueError('Use a boolean enabled value under [local_files].')
    return DevelopmentConfig(tuple(providers), desktop_identity, projects, local_files.get('enabled', False), provider)


class ToolAllowlist(Transform):
    def __init__(self, names):
        self.names = frozenset(names)

    async def list_tools(self, tools):
        return [tool for tool in tools if tool.name in self.names]

    async def get_tool(self, name, call_next, *, version=None):
        if name in self.names:
            return await call_next(name, version=version)
        return None

    async def list_resources(self, resources):
        return []

    async def get_resource(self, uri, call_next, *, version=None):
        return None

    async def list_resource_templates(self, templates):
        return []

    async def get_resource_template(self, uri, call_next, *, version=None):
        return None

    async def list_prompts(self, prompts):
        return []

    async def get_prompt(self, name, call_next, *, version=None):
        return None


def provider_arguments(item: McpSource) -> list[str]:
    args = list(item.args)
    if item.name != 'chrome_devtools':
        return args
    flags = _argument_names(args)
    isolated = '--isolated=true' in args or (
        '--isolated' in args and args[args.index('--isolated') + 1:args.index('--isolated') + 2] != ['false']
    )
    if isolated and not flags.intersection(_CHROME_ATTACH_FLAGS | _CHROME_DISPLAY_FLAGS):
        args.append('--headless')
    return args


def attach_mcp_providers(server, config: DevelopmentConfig) -> list:
    transports = []
    for item in config.providers:
        if item.command is not None:
            transport = StdioTransport(str(item.command), provider_arguments(item), env=item.env,
                                       cwd=str(item.command.parent))
        elif item.url is not None:
            transport = StreamableHttpTransport(item.url)
        else:
            raise ValueError(f'MCP provider {item.name!r} needs a local URL or executable.')
        provider = ProxyProvider(lambda transport=transport: Client(transport))
        provider.add_transform(ToolAllowlist(item.tools))
        server.add_provider(provider, namespace=item.name)
        transports.append(transport)
    return transports
