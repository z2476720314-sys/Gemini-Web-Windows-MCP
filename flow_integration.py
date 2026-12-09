"""Connect Flow image jobs to the existing user-owned Chrome and local file permissions."""
import asyncio
import filecmp
import re
import sys
import tempfile
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path, PureWindowsPath
from typing import Annotated
from urllib.parse import urlsplit

import httpx2
from fastmcp.exceptions import ToolError
from pydantic import Field

from flow_queue import FlowSubmissionDenied
from local_file_ops import _copy_file, _regular_file

_FLOW = 'flow.google.com'
_UUID = r'[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}'
_IMAGE_SUFFIXES = {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.avif', '.bmp'}
_FLOW_ACCESS = ('file_read', 'file_write', 'commands')


def flow_project_url(value: str) -> str:
    parts = urlsplit(value)
    if (parts.scheme != 'https' or parts.netloc.casefold() != _FLOW
            or not re.fullmatch(r'/project/' + _UUID + '/?', parts.path)):
        raise ValueError('Use the HTTPS address of a Google Flow project.')
    return f'https://{_FLOW}{parts.path.rstrip("/")}'


def read_devtools_marker(path: Path) -> tuple[int, str]:
    with path.open('rb') as stream:
        fields = stream.read(256).decode('ascii').splitlines()
    if (len(fields) != 2 or not fields[0].isdigit() or not 1024 <= int(fields[0]) <= 65535
            or not re.fullmatch(r'/devtools/browser/' + _UUID, fields[1])):
        raise ValueError('The dedicated Chrome DevTools marker is invalid.')
    return int(fields[0]), fields[1]


def enable_flow_dependencies() -> None:
    package_dir = Path(__file__).with_name('.runtime') / 'flow-deps'
    if package_dir.is_dir() and str(package_dir) not in sys.path:
        sys.path.append(str(package_dir))


class FlowChrome:
    def __init__(self, server, profile: Path):
        self.server = server
        self.profile = profile

    @asynccontextmanager
    async def connect(self):
        # This starts the same Chrome worker used by the configured browser tools.
        await self.server.call_tool('chrome_devtools_list_pages', {})
        deadline = asyncio.get_running_loop().time() + 14
        async with httpx2.AsyncClient(timeout=2, trust_env=False) as http:
            while True:
                try:
                    port, path = read_devtools_marker(self.profile / 'DevToolsActivePort')
                    origin = f'http://127.0.0.1:{port}'
                    response = await http.get(origin + '/json/version')
                    response.raise_for_status()
                    actual = urlsplit(response.json()['webSocketDebuggerUrl'])
                    if actual.scheme == 'ws' and actual.hostname == '127.0.0.1' and actual.port == port and actual.path == path:
                        break
                except (OSError, ValueError, KeyError, httpx2.HTTPError):
                    pass
                if asyncio.get_running_loop().time() >= deadline:
                    raise ToolError('The current headless Chrome did not expose its dedicated local Flow connection.')
                await asyncio.sleep(.3)

        enable_flow_dependencies()
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise ToolError('The Python Playwright dependency is required for Flow image jobs.') from exc
        async with async_playwright() as runtime:
            browser = await runtime.chromium.connect_over_cdp(origin, timeout=15_000)
            if not browser.contexts:
                raise ToolError('Flow Chrome has no browser context available.')
            # Disconnect the client at exit. The shared Chrome worker belongs to the MCP lifespan.
            yield browser.contexts[0]


class FlowPaths:
    def __init__(self, workspace, workspace_for, absolute_workspace_for, access):
        self.workspace = workspace
        self.workspace_for = workspace_for
        self.absolute_workspace_for = absolute_workspace_for
        self.access = access

    def require(self, *names):
        status = self.access.current_access()
        if any(not status.get(name) for name in names):
            raise PermissionError('Local access for this Flow operation is disabled.')

    @contextmanager
    def scope(self, raw: str, *, write=False):
        if PureWindowsPath(raw).is_absolute():
            absolute = Path(raw)
            if absolute.is_relative_to(self.workspace.root):
                raw = absolute.relative_to(self.workspace.root).as_posix()
            else:
                if self.absolute_workspace_for is None:
                    raise ValueError('This operation requires an authorized path in the workspace.')
                with self.absolute_workspace_for(raw, write=write) as (selected, relative):
                    yield selected.resolve(relative)
                return
        with self.workspace_for(None, None, write=write) as selected:
            yield selected.resolve(raw)

    def output(self, directory: str) -> str:
        self.require('file_write')
        with self.scope(directory, write=True) as authorized:
            authorized.mkdir(parents=True, exist_ok=True)
            if not authorized.is_dir():
                raise ValueError('Select a directory for Flow image downloads.')
            return str(authorized)

    def references(self, raw_paths: list[str]) -> list[str]:
        self.require('file_read')
        result=[]
        for item in raw_paths:
            with self.scope(item) as target:
                if target.suffix.casefold() not in _IMAGE_SUFFIXES:
                    raise ValueError('Flow references must be local image files.')
                _regular_file(target)
                result.append(str(target))
        return result


class GuardedFlowBrowser:
    def __init__(self, browser, paths: FlowPaths, state: Path):
        self.browser = browser
        self.paths = paths
        self.state = state

    @asynccontextmanager
    async def open(self, project_url):
        self.paths.require('file_read', 'commands')
        if project_url:
            project_url = flow_project_url(project_url)
        async with self.browser.open(project_url) as page:
            yield _GuardedPage(page, self.paths, self.state)


class _GuardedPage:
    def __init__(self, page, paths, state):
        self.page = page
        self.paths = paths
        self.state = state

    async def prepare(self, request):
        self.paths.require(*_FLOW_ACCESS)
        with tempfile.TemporaryDirectory(prefix='flow-input-', dir=self.state) as temporary:
            inputs=[]
            for index, raw in enumerate(request.get('references', [])):
                with self.paths.scope(raw) as path:
                    if path != Path(raw):
                        raise ValueError('A reference path changed after authorization.')
                    verified = _regular_file(path)
                    if path.suffix.casefold() not in _IMAGE_SUFFIXES:
                        raise ValueError('Flow references must be local image files.')
                    copied=Path(temporary)/f'image-{index}{path.suffix}'
                    _copy_file(path,copied,verified)
                    inputs.append(str(copied))
            info=await self.page.prepare({**request,'references':inputs})
            quote = info.get('quote')
            limit = request.get('max_credits')
            if limit is not None and (not isinstance(quote, int) or quote > limit):
                raise ValueError('Flow credits could not be confirmed within max_credits. Generation was not submitted.')
            return {**info, 'quota': quote, 'project_url':flow_project_url(info['project_url'])}

    async def scan(self):
        self.paths.require('file_read','commands')
        return await self.page.scan()

    async def scan_agent(self, known_ids):
        self.paths.require('file_read','commands')
        return await self.page.scan_agent(known_ids)

    async def submit(self):
        try:
            self.paths.require(*_FLOW_ACCESS)
        except PermissionError as error:
            raise FlowSubmissionDenied(str(error)) from error
        return await self.page.submit()

    async def download(self, media_id, directory, stem):
        self.paths.require('file_write','commands')
        with tempfile.TemporaryDirectory(prefix='flow-output-', dir=self.state) as temporary:
            source=Path(await self.page.download(media_id,Path(temporary),stem)).resolve(strict=True)
            if source.parent != Path(temporary).resolve() or source.suffix.casefold() not in _IMAGE_SUFFIXES:
                raise ValueError('Flow download was not a valid local image.')
            return self._publish(source,directory)

    async def download_collection(self, media, directory, stem):
        self.paths.require('file_write','commands')
        with tempfile.TemporaryDirectory(prefix='flow-collection-', dir=self.state) as temporary:
            local=Path(temporary).resolve()
            raw,entries=await self.page.download_collection(media,local,stem)
            source=Path(raw).resolve(strict=True)
            if source.parent!=local or source.suffix.casefold()!='.zip':
                raise ValueError('Flow returned an invalid collection file.')
            return self._publish(source,directory),entries

    def _publish(self, source, directory):
        info=_regular_file(source)
        if not info.st_size:
            raise ValueError('Flow returned an empty download.')
        self.paths.require('file_write','commands')
        with self.paths.scope(str(Path(directory)/source.name),write=True) as target:
            if target.parent != Path(directory):
                raise ValueError('The Flow download directory changed after authorization.')
            if target.exists():
                _regular_file(target)
                if not filecmp.cmp(source, target, shallow=False):
                    raise FileExistsError('A different file already exists at the requested Flow output path.')
            else:
                _copy_file(source,target,info)
        return target


def register_flow_tools(server, queue, paths: FlowPaths):
    @server.tool(annotations={'readOnlyHint':False,'openWorldHint':True,'destructiveHint':False})
    async def flow_generate(prompt: Annotated[str, Field(min_length=1,max_length=8000)],
                            request_id: Annotated[str, Field(min_length=1,max_length=128,pattern=r'^[A-Za-z0-9._-]+$')],
                            model: str | None=None, aspect_ratio: str | None='1:1',
                            count: Annotated[int,Field(ge=1,le=4)]=1,
                            reference_images: Annotated[list[str],Field(max_length=6)] | None=None,
                            output_directory: str='flow-output',
                            max_credits: Annotated[int, Field(ge=0)] | None=None) -> dict:
        """Queue image generation in its own Flow project. Reuse request_id on retry. Use flow_wait for status."""
        if not prompt.strip():
            raise ValueError('Provide an image prompt.')
        refs=paths.references(reference_images or [])
        request={'prompt':prompt,'model':model,'aspect_ratio':aspect_ratio,'count':count,'references':refs,
                 'project_url':None, 'max_credits':max_credits,
                 'output_dir':paths.output(output_directory)}
        return await queue.generate(request,request_id)

    @server.tool(annotations={'readOnlyHint':False,'openWorldHint':True,'destructiveHint':False})
    async def flow_agent_images(scenes: Annotated[list[str], Field(min_length=2,max_length=4)],
                                request_id: Annotated[str, Field(min_length=1,max_length=128,pattern=r'^[A-Za-z0-9._-]+$')],
                                output_directory: str='flow-output') -> dict:
        """Send separate scenes to Flow Agent and save one original-image ZIP. Use flow_wait with the returned job ID."""
        paths.require(*_FLOW_ACCESS)
        if any(not scene.strip() or len(scene)>2000 or re.search(r'MCP-SCENE-\d+', scene, re.IGNORECASE) for scene in scenes):
            raise ValueError('Each scene needs 1 to 2000 characters and must omit the reserved MCP scene identifiers.')
        request={'scenes':[scene.strip() for scene in scenes],'count':len(scenes),'references':[],
                 'project_url':None,'output_dir':paths.output(output_directory)}
        return await queue.generate(request,request_id)

    @server.tool(annotations={'readOnlyHint':False,'idempotentHint':True,'openWorldHint':True,'destructiveHint':False})
    async def flow_wait(job_id: str, wait_seconds: Annotated[int,Field(ge=0,le=8)]=0) -> dict:
        """Check the saved image job. Continue using this job ID after any waiting timeout."""
        return await queue.wait(job_id,wait_seconds)

    @server.tool(annotations={'readOnlyHint':False,'openWorldHint':True,'idempotentHint':True,'destructiveHint':False})
    async def flow_retry_download(job_id: str) -> dict:
        """Retry download for existing Flow images or an Agent ZIP using the original job ID."""
        return await queue.retry_download(job_id)
