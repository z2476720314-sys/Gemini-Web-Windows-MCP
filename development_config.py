import logging
import os
import re
import shutil
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePath, PureWindowsPath
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastmcp import Client
from fastmcp.client.transports import StdioTransport, StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp.server.providers.proxy import ProxyProvider
from fastmcp.server.transforms import Transform
from pydantic import Field

from skill_router import RouterSkills


READ_ONLY = {'readOnlyHint': True, 'idempotentHint': True, 'openWorldHint': False}
SKILL_TEXT_LIMIT = 128 * 1024
SERENA_READ_TOOLS = (
    'find_symbol', 'find_referencing_symbols', 'get_diagnostics_for_file',
    'get_symbols_overview', 'find_declaration', 'find_implementations',
)
SERENA_WRITE_TOOLS = (
    'rename_symbol', 'replace_symbol_body', 'insert_before_symbol',
    'insert_after_symbol', 'safe_delete_symbol',
)
SERENA_TOOLS = (*SERENA_READ_TOOLS, *SERENA_WRITE_TOOLS)
LOGGER = logging.getLogger(__name__)


DEVELOPMENT_INSTRUCTIONS = (
    'This connected app works on the authorized local Windows development workspace. '
    'Its read-only prepare_development_task tool maps a classified local development intent '
    'to enabled skills and project tools without editing files or running commands. '
    'It can search the configured local .agent or .agents Skill directories with search_skills '
    'and load a chosen SKILL.md or its references in place with read_skill. '
    'For every incoming user request, call route_skill first: it matches the request against the '
    'local _ROUTER.md intent table and returns the skills to load, already checked against what the '
    'host can actually load. Read the whole decision table with read_skill_router, and audit router '
    'drift against the live catalog with skill_router_catalog. '
    'When the user asks to review, audit, or inspect code, call the Serena MCP tools directly '
    '(serena_get_symbols_overview, serena_find_symbol, serena_find_referencing_symbols, '
    'serena_get_diagnostics_for_file) and review with symbol-level evidence rather than skimming '
    'whole files; route_skill reports that workflow under code_review.'
)


@dataclass(frozen=True)
class McpSource:
    name: str
    tools: tuple[str, ...]
    command: Path | None = None
    args: tuple[str, ...] = ()
    url: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    builtin_serena: bool = False
    flow_profile: Path | None = None


@dataclass(frozen=True)
class SurfaceConfig:
    desktop_rpa: bool = True
    direct_serena: bool = True
    flow_images: bool = True


@dataclass(frozen=True)
class DevelopmentConfig:
    skills: dict[str, Path] = field(default_factory=dict)
    skill_roots: tuple[Path, ...] = ()
    providers: tuple[McpSource, ...] = ()
    desktop_identity: Path | None = None
    projects: dict[str, Path] = field(default_factory=dict)
    local_files: bool = False
    surface: SurfaceConfig = field(default_factory=SurfaceConfig)
    desktop_provider: str | None = None


def is_within(path: PurePath, root: PurePath) -> bool:
    return path.parts[:len(root.parts)] == root.parts


def is_visible_skill_path(path: Path, root: Path) -> bool:
    return is_within(path, root) and all(not part.startswith('.') for part in path.parts[len(root.parts):])


def _host_path(base: Path, workspace: Path, value: str, description: str) -> Path:
    path = (base / value).resolve()
    if is_within(path, workspace):
        raise ValueError(f'{description} must be outside the workspace.')
    return path


FLOW_CHROME_MARKER = 'chrome-flow.enabled'
_CHROME_ATTACH_FLAGS = {'--browserurl', '--browser-url', '-u', '--wsendpoint', '--ws-endpoint', '-w',
                        '--autoconnect', '--auto-connect', '--cdp-endpoint'}
_CHROME_PROFILE_FLAGS = {'--userdatadir', '--user-data-dir'}
_CHROME_DISPLAY_FLAGS = {'--headless', '--no-headless'}


def _argument_names(args) -> set[str]:
    return {arg.partition('=')[0].casefold() for arg in args if arg.startswith('-')}


def flow_profile_path(state: Path) -> Path:
    profile = state.resolve() / 'flow-chrome-profile'
    if profile.resolve() != profile or (profile.exists() and not profile.is_dir()):
        raise ValueError('Flow profile must be a regular directory under local MCP state.')
    return profile


def _chrome_launch_overrides(item: McpSource) -> bool:
    if '--config' in _argument_names(item.args):
        return True
    if local := item.env.get('LOCALAPPDATA') or os.environ.get('LOCALAPPDATA'):
        if (Path(local) / 'Google' / 'cd4a' / 'config.json').is_file():
            return True
    options = iter(item.args)
    for arg in options:
        name, equal, value = arg.partition('=')
        if name.casefold() in {'--chromearg', '--chrome-arg'}:
            inner = value if equal else next(options, '')
            if inner.strip().casefold().startswith(('--user-data-dir', '--profile-directory')):
                return True
    return False


def supports_managed_flow_profile(item: McpSource) -> bool:
    return (item.name == 'chrome_devtools' and item.command is not None
            and not _argument_names(item.args).intersection(_CHROME_ATTACH_FLAGS | _CHROME_PROFILE_FLAGS)
            and not _chrome_launch_overrides(item))


def load_development_config(path: Path, workspace: Path) -> DevelopmentConfig:
    workspace = workspace.resolve(strict=True)
    config_path = _host_path(path.absolute().parent, workspace, path.name, 'Development configuration')
    if not config_path.exists():
        return DevelopmentConfig()
    with config_path.open('rb') as stream:
        document = tomllib.load(stream)
    base = config_path.parent
    skills = {}
    for name, location in document.get('skills', {}).items():
        try:
            directory = (base / location).resolve(strict=True)
        except FileNotFoundError:
            LOGGER.warning('Skipped unavailable local Skill: %s', name)
            continue
        skill_file = (directory / 'SKILL.md').resolve()
        if not is_visible_skill_path(skill_file, directory) or not directory.is_dir():
            raise ValueError(f'Skill {name!r} must contain a local SKILL.md.')
        if not skill_file.is_file():
            LOGGER.warning('Skipped local Skill with no SKILL.md: %s', name)
            continue
        skills[name] = directory

    roots = document.get('skill_catalog', {}).get('roots', [])
    if not isinstance(roots, list) or any(not isinstance(root, str) or not root for root in roots):
        raise ValueError('Skill catalog roots must be a list of directory paths.')
    catalog_roots = []
    for location in roots:
        try:
            library = (base / location).resolve(strict=True)
        except FileNotFoundError:
            LOGGER.warning('Skipped unavailable local Skill catalog.')
            continue
        if not library.is_dir():
            raise ValueError('A configured Skill catalog root is not a directory.')
        catalog_roots.append(library)
        for folder in sorted(library.iterdir(), key=lambda path: path.name.casefold()):
            if folder.name.startswith('.') or folder.name in skills or not folder.is_dir():
                continue
            directory = folder.resolve()
            if directory == library or not is_visible_skill_path(directory, library):
                continue
            skill_file = (directory / 'SKILL.md').resolve()
            if is_visible_skill_path(skill_file, directory) and skill_file.is_file():
                skills[folder.name] = directory

    providers = []
    serena = document.get('serena')
    if serena is not None:
        executable = _host_path(base, workspace, serena['command'], 'Serena executable')
        serena_home = _host_path(base, workspace, 'serena', 'Serena state')
        runtime_env = {key: os.environ[key] for key in ('UV_CACHE_DIR', 'UV_PYTHON_INSTALL_DIR', 'UV_OFFLINE')
                       if key in os.environ}
        uvx = os.environ.get('UVX') or shutil.which('uvx.exe')
        if uvx:
            runtime_env['UVX'] = str(_host_path(Path.cwd(), workspace, uvx, 'Serena uvx executable'))
        runtime_env['SERENA_HOME'] = str(serena_home)
        if serena.get('offline', False):
            runtime_env['UV_OFFLINE'] = '1'
        providers.append(McpSource('serena', SERENA_TOOLS, executable, (
            'start-mcp-server', '--transport', 'stdio', '--project', str(workspace),
            '--context', 'claude-code', '--agent-interface', 'tools', '--enable-web-dashboard', 'false',
            '--open-web-dashboard', 'false', '--enable-gui-log-window', 'false', '--log-level', 'ERROR',
        ), env=runtime_env, builtin_serena=True))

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
            provider = McpSource(name, tuple(tools), executable,
                                 tuple(arg.replace('{workspace}', str(workspace)) for arg in args), env=environment)
            if (base / FLOW_CHROME_MARKER).is_file() and supports_managed_flow_profile(provider):
                provider = replace(provider, flow_profile=flow_profile_path(base))
            providers.append(provider)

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
    raw_surface = document.get('surface', {})
    if not isinstance(raw_surface, dict):
        raise ValueError('Use a [surface] table with boolean switches.')
    allowed_surface = {'desktop_rpa', 'direct_serena', 'flow_images'}
    unknown_surface = sorted(set(raw_surface) - allowed_surface)
    if unknown_surface:
        raise ValueError(f'Unknown [surface] option(s): {", ".join(unknown_surface)}.')
    for key, value in raw_surface.items():
        if not isinstance(value, bool):
            raise ValueError(f'Use a boolean value for [surface].{key}.')
    surface = SurfaceConfig(**raw_surface)
    return DevelopmentConfig(skills, tuple(catalog_roots), tuple(providers), desktop_identity, projects,
                             local_files.get('enabled', False), surface, provider)


def skill_description(root: Path) -> str:
    manifest = (root / 'SKILL.md').resolve()
    if not is_visible_skill_path(manifest, root):
        return ''
    try:
        with manifest.open('rb') as stream:
            lines = stream.read(8192).decode('utf-8-sig', errors='replace').splitlines()
    except OSError:
        return ''
    if not lines or lines[0].strip() != '---':
        return ''
    end = next((index for index, line in enumerate(lines[1:], 1) if line.strip() == '---'), 0)
    if not end:
        return ''
    for index, line in enumerate(lines[1:end], 1):
        if line.startswith('description:'):
            description = line.partition(':')[2].strip()
            if description.startswith(('>', '|')):
                parts = []
                for part in lines[index + 1:end]:
                    if part and not part[0].isspace():
                        break
                    parts.append(part.strip())
                description = ' '.join(parts)
            return ' '.join(description.strip("'\"").split())[:600]
    return ''


def register_skill_tools(server, config: DevelopmentConfig) -> None:
    routers = [RouterSkills(root, config.skills) for root in config.skill_roots]
    routers = [router for router in routers if router.available()]

    def router_aliases() -> dict[str, str]:
        """Directory -> call name, from whichever router document is present."""
        for router in routers:
            aliases = router.table().aliases
            if aliases:
                return dict(aliases)
        return {}

    @server.tool(annotations=READ_ONLY)
    def prepare_development_task(
        intent: Annotated[Literal['inspect', 'debug', 'edit', 'debug_edit', 'verify', 'review', 'other'],
                          Field(description='User-authorized local intent; other for generic questions or non-local work.')],
        allow_commands: Annotated[bool, Field(description='False when the user excludes command-backed tools.')],
    ) -> dict:
        """Map an explicit local project intent and its command allowance to available Skill names and tools."""
        if intent == 'other':
            return {'applies': False, 'skills': [], 'tools': []}
        debug = intent in ('debug', 'debug_edit')
        edit = intent in ('edit', 'debug_edit')
        verify = intent == 'verify'
        review = intent == 'review'

        skills = [name for name, enabled in (
            ('systematic-debugging', debug),
            ('test-driven-development', edit and allow_commands),
            ('lint-and-validate', (edit or verify) and allow_commands),
            ('requesting-code-review', review),
            ('review-agent', review),
        ) if enabled and name in config.skills]
        tools = ['project_info', 'list_directory', 'read_lines']
        serena = next((source for source in config.providers if source.name == 'serena'), None)
        if allow_commands:
            tools.append('search_code')
        # A review is symbol-driven: Serena is the reviewer, so its tools are
        # offered regardless of the command switch (they never run a shell).
        if serena is not None and (review or allow_commands):
            if config.surface.direct_serena:
                tools.extend(f'serena_{name}' for name in SERENA_READ_TOOLS if name in serena.tools and (
                    name != 'get_diagnostics_for_file' or (debug or review)
                ))
                if edit:
                    tools.extend(f'serena_{name}' for name in SERENA_WRITE_TOOLS if name in serena.tools)
            else:
                tools.append('task_serena')
        if review:
            tools.extend(('git_diff', 'read_files_batch'))
        if edit and allow_commands:
            tools.append('apply_patch')
        if edit and not allow_commands:
            tools.extend(('read_file', 'write_file'))
        if allow_commands and (edit or verify):
            tools.extend(('start_job', 'job_status', 'read_job_output'))
        if allow_commands and (edit or intent == 'inspect'):
            tools.append('git_diff')
        LOGGER.info('Prepared local development context: intent=%s skills=%s', intent, ', '.join(skills) or 'none')
        return {'applies': True, 'skills': skills, 'tools': tools}

    @server.tool(annotations=READ_ONLY)
    def list_skills() -> list[str]:
        """List Skill names enabled locally by the owner, including configured .agent and .agents catalogs."""
        return sorted(config.skills)

    @server.tool(annotations=READ_ONLY)
    def search_skills(query: Annotated[str, Field(min_length=1, max_length=160)],
                      limit: Annotated[int, Field(ge=1, le=20)] = 8) -> list[dict[str, str]]:
        """Find local Skills by name or short keywords, for example python code style or test-driven development."""
        words = set(re.findall(r'[^\W_]+', query.casefold()))
        normalized = ' '.join(re.findall(r'[^\W_]+', query.casefold()))
        matches = []
        for name, root in config.skills.items():
            skill_name = ' '.join(re.findall(r'[^\W_]+', name.casefold()))
            description = skill_description(root)
            score = (100 if normalized and normalized == skill_name else 0) + sum(
                3 if word in skill_name.split() else int(word in description.casefold()) for word in words
            )
            if score:
                matches.append((-score, name, description))
        matches.sort(key=lambda match: (match[0], match[1].casefold()))
        selected = [{'name': name, 'description': description} for _, name, description in matches[:limit]]
        LOGGER.info('Searched local Skill catalog: matches=%d', len(selected))
        return selected

    @server.tool(annotations=READ_ONLY)
    def read_skill(name: str, reference: str = 'SKILL.md') -> str:
        """Read an enabled local SKILL.md or a relative text reference from the same skill folder.

        Accepts either the directory name or the call name the router uses, so
        a routed result such as ``grill-me`` loads the ``grilling`` folder.
        """
        root = config.skills.get(name)
        resolved = name
        if root is None:
            directory = next((source for source, alias in router_aliases().items() if alias == name), None)
            if directory is not None:
                root = config.skills.get(directory)
                resolved = directory
        if root is None:
            raise ToolError('That local skill is not enabled.')
        relative = PureWindowsPath(reference)
        if relative.anchor or not relative.parts or any(part.startswith('.') or ':' in part for part in relative.parts):
            raise ToolError('Use a relative reference inside the enabled skill.')
        target = root.joinpath(*relative.parts).resolve()
        if not is_visible_skill_path(target, root) or not target.is_file():
            raise ToolError('The reference is unavailable inside this skill.')
        with target.open('rb') as stream:
            data = stream.read(SKILL_TEXT_LIMIT + 1)
        if len(data) > SKILL_TEXT_LIMIT:
            raise ToolError('The skill reference exceeds 128 KiB.')
        text = data.decode('utf-8-sig')
        LOGGER.info('Read local Skill: %r', resolved)
        return text

    @server.tool(annotations=READ_ONLY)
    def route_skill(request: Annotated[str, Field(min_length=2, max_length=2000)],
                    limit: Annotated[int, Field(ge=1, le=10)] = 5) -> dict:
        """Match a user request against the local _ROUTER.md intent table and return loadable skills.

        Call this first for every incoming task, before choosing any skill or
        tool. Results are cross-checked against the live catalog, so a row that
        points at a skill the host cannot load is reported with loadable=false.
        """
        if not routers:
            return {'available': False,
                    'hint': 'No _ROUTER.md under an enabled skill catalog root.',
                    'matches': []}
        results = [router.route(request, limit) for router in routers]
        merged: dict[str, dict] = {}
        for result in results:
            for match in result.get('matches', []):
                known = merged.get(match['skill'])
                if known is None or match['score'] > known['score']:
                    merged[match['skill']] = match
        ordered = sorted(merged.values(), key=lambda item: (-item['score'], item['skill']))[:limit]
        best = next((item for item in ordered if item['loadable']), None)
        review = next((result['code_review'] for result in results if result.get('code_review')), None)
        if review is not None:
            serena = next((source for source in config.providers if source.name == 'serena'), None)
            review['serena_available'] = serena is not None
            if serena is not None:
                if config.surface.direct_serena:
                    review['tools'] = [f'serena_{name}' for name in SERENA_READ_TOOLS if name in serena.tools]
                    review['workflow'] = [step for step in review['workflow']
                                          if step.split('(')[0] in review['tools']]
                else:
                    review['tools'] = ['task_serena']
                    review['workflow'] = [
                        'task_serena(operation="get_symbols_overview")',
                        'task_serena(operation="find_symbol")',
                        'task_serena(operation="find_referencing_symbols")',
                        'task_serena(operation="get_workspace_diagnostics")',
                    ]
        LOGGER.info('Routed request against %d router(s): matches=%d review=%s',
                    len(results), len(ordered), bool(review))
        if review is not None and review.get('serena_available'):
            guidance = ('Code review detected: call the Serena MCP tools above directly, '
                        'then report findings with symbol and diagnostic evidence.')
        elif best:
            guidance = f"Load it with read_skill(name='{best['skill']}') before acting."
        else:
            guidance = 'No loadable match; follow section 4 (fallback) of the router.'
        return {
            'available': True,
            'routers': [result['router'] for result in results],
            'matches': ordered,
            'code_review': review,
            'next': guidance,
        }

    @server.tool(annotations=READ_ONLY)
    def read_skill_router() -> str:
        """Read the full local _ROUTER.md decision table (intent index, rules, and inventory)."""
        if not routers:
            raise ToolError('No _ROUTER.md under an enabled skill catalog root.')
        router = routers[0]
        text = router.read()
        LOGGER.info('Read local Skill router: %s', router.path)
        return text

    @server.tool(annotations=READ_ONLY)
    def skill_router_catalog() -> dict:
        """Report how the router document and the live skill catalog disagree."""
        if not routers:
            return {'available': False, 'hint': 'No _ROUTER.md under an enabled skill catalog root.'}
        reports = [router.catalog() for router in routers]
        LOGGER.info('Reported router catalog state for %d root(s)', len(reports))
        return reports[0] if len(reports) == 1 else {'roots': reports}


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


def provider_arguments(item: McpSource, *, flow_debug: bool = False) -> list[str]:
    args = list(item.args)
    if item.name != 'chrome_devtools':
        return args
    if item.flow_profile is not None:
        saved = []
        skip_boolean = False
        for arg in args:
            if skip_boolean and arg.casefold() in {'true', 'false'}:
                skip_boolean = False
                continue
            name, equal, _ = arg.partition('=')
            if name.casefold() in _CHROME_DISPLAY_FLAGS | {'--isolated', '--no-isolated'}:
                skip_boolean = not equal
            else:
                skip_boolean = False
                saved.append(arg)
        args = [*saved, '--headless', f'--userDataDir={item.flow_profile}']
        if flow_debug:
            args.extend(('--chromeArg=--remote-debugging-port=0', '--chromeArg=--remote-debugging-address=127.0.0.1'))
        return args
    flags = _argument_names(args)
    isolated = '--isolated=true' in args or (
        '--isolated' in args and args[args.index('--isolated') + 1:args.index('--isolated') + 2] != ['false']
    )
    if isolated and not flags.intersection(_CHROME_ATTACH_FLAGS | _CHROME_DISPLAY_FLAGS):
        args.append('--headless')
    return args


def attach_mcp_providers(server, config: DevelopmentConfig, *, flow_profile: Path | None = None) -> list:
    transports = []
    for item in config.providers:
        if item.builtin_serena and not config.surface.direct_serena:
            continue
        transport: StdioTransport | StreamableHttpTransport
        if item.command is not None:
            args = provider_arguments(item, flow_debug=flow_profile is not None and item.flow_profile == flow_profile)
            transport = StdioTransport(str(item.command), args, env=item.env, cwd=str(item.command.parent))
        elif item.url is not None:
            transport = StreamableHttpTransport(item.url)
        else:
            raise ValueError(f'MCP provider {item.name!r} needs a local URL or executable.')
        provider = ProxyProvider(lambda transport=transport: Client(transport))
        provider.add_transform(ToolAllowlist(item.tools))
        server.add_provider(provider, namespace=item.name)
        transports.append(transport)
    return transports
