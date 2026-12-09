"""Drive Flow's standard image composer through a dedicated page in the managed Chrome."""

import asyncio
import hashlib
import mimetypes
import os
import re
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from playwright.async_api import Browser, Error, expect

HOME = 'https://flow.google.com/'
CONTROL_MS = 8000
NAVIGATION_MS = 30000
UPLOAD_MS = 90000
DOWNLOAD_MS = 60000
FLOW_ID = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
PROJECT_PATH = r'/project/' + FLOW_ID
MEDIA_ID = re.compile(r'[A-Za-z0-9_-]{1,128}')
TILES = 'flow-grid-tile-container'
COMPOSER = 'flow-project-page flow-prompt-box'
REFERENCE_PREFIX = 'mcp-flow-reference-'
CREDIT_QUOTE = re.compile(r'^([\d,]+)\s*(?:credits?|积分)$', re.IGNORECASE)
CREDIT_BALANCE = re.compile(r'^([\d,]+)\s*(?:Google Flow (?:credits(?: remaining)?|积分))$', re.IGNORECASE)
AGENT_SWITCH = re.compile(r'^(?:Flow Agent|Agent|Flow\s*智能体|流量代理)$')
AGENT_EDITOR = 'flow-prompt-box .ProseMirror[contenteditable="true"], flow-agent-panel .ProseMirror[contenteditable="true"]'
AGENT_REUSE = re.compile(r'^(?:Reuse prompt|重用提示|重复使用提示|重新使用提示|复用提示)$')
COLLECTION_LIST = re.compile(r'^(?:Collections|收藏集|集合|合集)$')
CREATE_COLLECTION = re.compile(r'^(?:Create collection|创建集合|创建合集)$')
RENAME_COLLECTION = re.compile(r'^(?:Rename item|重命名项目|重命名项|重命名条目)$')
MORE_OPTIONS = re.compile(r'^(?:More options|更多选项|更多操作)$')
DOWNLOAD_COLLECTION = re.compile(r'^(?:Download collection|下载集合|下载合集)$')
AGENT_STOP = re.compile(r'^(?:Stop|Stop generation|停止|停止生成)$')
SCENE_TAG = re.compile(r'(?<![\w-])MCP-SCENE-\d{3}(?![\w-])')
IMAGE_MODE = re.compile(r'^(?:Image|图片)$')
MODEL_FAMILY = re.compile(r'^(?:Select model family|选择模型系列|选择模型)$')
ASPECT_LABEL = r'(?:Aspect ratio\s*:|宽高比\s*[:：])'


def project_address(url: str) -> str:
    parts = urlsplit(url)
    prefix = {'flow.google.com': '', 'labs.google': '/fx/tools/flow'}.get(parts.netloc)
    if parts.scheme != 'https' or prefix is None or not re.fullmatch(prefix + PROJECT_PATH + '/?', parts.path):
        raise ValueError('Expected a Google Flow HTTPS project URL.')
    return HOME.rstrip('/') + parts.path[len(prefix):].rstrip('/')


def _model_matches(shown: str, model: str) -> bool:
    # Flow adorns the selected model with icon text and may hide its model picker for some ratios.
    return bool(re.search(rf'(?<![\w.]){re.escape(model)}(?![\w.]|\s+(?:Lite|Pro|Flash)\b)', shown, re.IGNORECASE))


def _original_extension(path: Path) -> str:
    with path.open('rb') as stream:
        return _image_suffix(stream.read(16))


def _image_suffix(header: bytes) -> str:
    if header.startswith(b'\x89PNG\r\n\x1a\n'):
        return '.png'
    if header.startswith(b'\xff\xd8\xff'):
        return '.jpg'
    if header.startswith(b'RIFF') and header[8:12] == b'WEBP':
        return '.webp'
    if header[4:12] in (b'ftypavif', b'ftypavis'):
        return '.avif'
    if header.startswith((b'GIF87a', b'GIF89a')):
        return '.gif'
    if header.startswith(b'BM'):
        return '.bmp'
    raise RuntimeError('Flow download did not contain a supported original image.')


def _publish_download(temporary: Path, directory: Path, stem: str) -> Path:
    target = directory / (stem + _original_extension(temporary))
    # Windows rename fails if the destination exists. A hard link gives the same guarantee on Unix.
    try:
        if os.name == 'nt':
            temporary.rename(target)
        else:
            os.link(temporary, target)
    except FileExistsError:
        if target.is_symlink() or not target.is_file() or target.stat().st_size != temporary.stat().st_size:
            raise
        with target.open('rb') as published, temporary.open('rb') as downloaded:
            if hashlib.file_digest(published, 'sha256').digest() != hashlib.file_digest(downloaded, 'sha256').digest():
                raise
    return target


def collection_entries(archive: Path, media_ids: list[str]) -> dict[str, str]:
    by_prefix = {media_id[:8].lower(): media_id for media_id in media_ids}
    if len(by_prefix) != len(media_ids):
        raise ValueError('Flow media IDs cannot be uniquely matched to the collection file names.')
    entries: dict[str, str] = {}
    with ZipFile(archive) as content:
        for member in content.infolist():
            if not re.fullmatch(r'[^/\\:]+', member.filename):
                raise ValueError('Flow sent an unexpected file path inside the collection ZIP.')
            tag = re.search(r'_([a-fA-F0-9]{8})\.[^.]+$', member.filename)
            media_id = by_prefix.get(tag[1].lower()) if tag else None
            if not media_id or media_id in entries:
                raise ValueError('Flow collection ZIP does not contain exactly the expected scene images.')
            with content.open(member) as image:
                _image_suffix(image.read(16))
            entries[media_id] = member.filename
        if len(entries) != len(media_ids) or content.testzip() is not None:
            raise ValueError('Flow collection ZIP is damaged or lacks the expected scene images.')
    return entries


class FlowBrowser:
    def __init__(self, connector):
        self.connector = connector

    @asynccontextmanager
    async def open(self, project_url: str | None):
        address = project_address(project_url) if project_url else None
        async with self.connector() as connection:
            if isinstance(connection, Browser):
                if len(connection.contexts) != 1:
                    raise RuntimeError('Managed Chrome must have exactly one browser context.')
                connection = connection.contexts[0]
            page = await connection.new_page()
            try:
                adapter = FlowPage(page, address)
                if address:
                    await adapter.navigate(address)
                yield adapter
            finally:
                with suppress(Error):
                    await page.close()


class FlowPage:
    def __init__(self, page, address: str | None):
        self.page = page
        self.address = address
        self.composer = page.locator(COMPOSER)
        self.settings = page.get_by_role('button', name=re.compile(r'^(?:Settings trigger|设置触发器)$'))
        self.start = page.get_by_role('button', name=re.compile(r'^(?:Start generation|开始生成)$'))
        self.prepared = False
        self.submitted = False

    async def navigate(self, address: str):
        await self.page.goto(address + '?hl=en', wait_until='domcontentloaded', timeout=NAVIGATION_MS)
        if self._project_on_page() != address:
            raise RuntimeError('Flow did not open the requested project. Check the managed Chrome login.')
        await self.page.locator('flow-project-page').wait_for(state='attached', timeout=NAVIGATION_MS)
        await self._show_images()

    def _project_on_page(self):
        try:
            return project_address(self.page.url)
        except ValueError:
            return None

    async def _show_images(self):
        nav = self.page.get_by_role('navigation', name=re.compile(r'^(?:Project navigation|项目导航)$'))
        label = re.compile(r'^(?:Images|图片)$')
        images = nav.get_by_role('button', name=label).or_(
            nav.get_by_role('link', name=label)
        )
        if await images.count() == 1 and await images.is_visible():
            await images.click(timeout=CONTROL_MS)

    async def _create_project(self):
        await self.page.goto(HOME + '?hl=en', wait_until='domcontentloaded', timeout=NAVIGATION_MS)
        new_project = self.page.get_by_role(
            'button', name=re.compile(r'^(?:add\s*)?(?:New project|新建项目|创建项目)$', re.IGNORECASE),
        )
        try:
            await new_project.click(timeout=NAVIGATION_MS)
            await self.page.wait_for_url(re.compile(PROJECT_PATH + r'(?:[/?#]|$)'), timeout=NAVIGATION_MS)
        except Error as exc:
            raise RuntimeError('Flow could not open a new project. Check that managed Chrome is signed into Flow.') from exc
        self.address = self._project_on_page()
        if self.address is None:
            raise RuntimeError('Flow returned an unexpected project URL.')
        await self.page.locator('flow-project-page').wait_for(state='attached', timeout=NAVIGATION_MS)
        await self._show_images()

    async def _select_radio(self, name: str | re.Pattern[str]):
        radio = self.page.get_by_role('radio', name=name, exact=True)
        if not await radio.is_checked(timeout=CONTROL_MS):
            await radio.click(timeout=CONTROL_MS)
        await expect(radio).to_be_checked(timeout=CONTROL_MS)

    async def _select_model(self, model: str):
        family = self.page.get_by_role('button', name=MODEL_FAMILY)
        if await family.is_visible():
            if _model_matches(await family.inner_text(), model):
                return
            await family.click(timeout=CONTROL_MS)
            options = self.page.get_by_role('menuitem').filter(visible=True)
            await options.first.wait_for(state='visible', timeout=CONTROL_MS)
            option = self.page.get_by_role('menuitem', name=model, exact=True).filter(visible=True)
            if await option.count() != 1:
                available = ', '.join(await options.all_inner_texts())
                raise RuntimeError(f'Flow does not offer model "{model}" here. Visible choices: {available}')
            await option.click(timeout=CONTROL_MS)

    async def _select_ratio(self, ratio: str):
        ratio_button = self.page.get_by_role('button', name=re.compile(rf'^{ASPECT_LABEL}'))
        if not await ratio_button.is_visible():
            await self._select_radio(ratio)
            return
        selected = self.page.get_by_role('button', name=re.compile(rf'^{ASPECT_LABEL}\s*{re.escape(ratio)}$'))
        if not await selected.is_visible():
            await ratio_button.click(timeout=CONTROL_MS)
            option = self.page.get_by_role('menuitemradio', name=re.compile(rf'(?<!\d){re.escape(ratio)}(?!\d)'))
            await option.click(timeout=CONTROL_MS)
        await expect(selected).to_be_visible(timeout=CONTROL_MS)

    async def _upload_reference(self, file: Path):
        name = REFERENCE_PREFIX + uuid4().hex + file.suffix.lower()
        media_type = mimetypes.guess_type(file.name)[0]
        if not media_type or not media_type.startswith('image/'):
            raise RuntimeError(f'Flow reference is not a supported image: {file.name}')
        add_media = self.page.get_by_role('button', name=re.compile(r'^(?:Add media menu|添加媒体菜单|添加媒体)$'))
        await add_media.click(timeout=CONTROL_MS)
        async with self.page.expect_file_chooser(timeout=CONTROL_MS) as chooser:
            await self.page.get_by_role('menuitem', name=re.compile(r'^(?:Upload|上传|上传媒体)$')).click(
                timeout=CONTROL_MS,
            )
        await (await chooser.value).set_files({
            'name': name,
            'mimeType': media_type,
            'buffer': file.read_bytes(),
        }, timeout=UPLOAD_MS)

        picker = self.page.get_by_role('listbox', name=re.compile(r'^(?:Asset list|素材列表|资源列表)$'))
        add_ingredient = self.page.get_by_role(
            'button', name=re.compile(r'^(?:Add ingredients to the prompt box|向提示框添加素材|添加素材)$'),
        )
        await add_ingredient.click(timeout=CONTROL_MS)
        all_assets = self.page.get_by_role('tab', name=re.compile(r'^(?:All|全部)$'))
        if await all_assets.is_visible() and await all_assets.get_attribute('aria-selected') != 'true':
            await all_assets.click(timeout=CONTROL_MS)
        option = picker.get_by_role('option', name=re.compile(rf'^{re.escape(name)}(?:\s|$)'))
        await option.click(timeout=UPLOAD_MS)
        attach = self.page.get_by_role('button', name=re.compile(r'^(?:Add to prompt|添加到提示|添加到提示词)$'))
        await attach.click(timeout=CONTROL_MS)
        await picker.wait_for(state='hidden', timeout=CONTROL_MS)

    async def _read_visible_credits(self, pattern: re.Pattern[str]) -> int | None:
        amount = self.page.get_by_role('link', name=pattern).filter(visible=True)
        if await amount.count() != 1:
            return None
        label = (await amount.get_attribute('aria-label')) or await amount.inner_text()
        match = pattern.fullmatch(' '.join(label.split()))
        return int(match[1].replace(',', '')) if match else None

    async def _prepare_agent(self, scenes: list[str]) -> dict:
        agent = self.page.get_by_role('button', name=AGENT_SWITCH)
        editor = self.page.locator(AGENT_EDITOR).filter(visible=True)
        if await agent.get_attribute('aria-pressed', timeout=CONTROL_MS) != 'true':
            await agent.click(timeout=CONTROL_MS)
            await expect(agent).to_have_attribute('aria-pressed', 'true', timeout=CONTROL_MS)
        await expect(editor).to_have_count(1, timeout=CONTROL_MS)
        instructions = (
            f'Generate exactly {len(scenes)} still images now, one per scene. '
            'Use the image generation tool only. Do not create video, audio, or collections. '
            'Keep each exact scene identifier at the start of its image generation prompt, '
            'and do not draw that identifier in the image. Start generation now.'
        )
        prompts = ' '.join(f'MCP-SCENE-{index:03d}: {scene.strip()}' for index, scene in enumerate(scenes, 1))
        await editor.fill(f'{instructions} {prompts}', timeout=CONTROL_MS)
        await expect(self.start).to_be_enabled(timeout=CONTROL_MS)
        self.prepared = True
        return {'project_url': self.address}

    async def prepare(self, request: dict) -> dict:
        if self.prepared or self.submitted:
            raise RuntimeError('Flow page already prepared for another submission.')
        if self.address is None:
            await self._create_project()
        if request.get('scenes'):
            return await self._prepare_agent(request['scenes'])

        agent_close = self.page.locator('flow-agent-panel .agent-panel-header').get_by_role(
            'button', name=re.compile(r'^(?:Close|关闭)$'),
        )
        if await agent_close.is_visible():
            await agent_close.click(timeout=CONTROL_MS)
        agent = self.page.get_by_role('button', name=AGENT_SWITCH)
        if await agent.is_visible() and await agent.get_attribute('aria-pressed') == 'true':
            await agent.click(timeout=CONTROL_MS)
            await expect(agent).to_have_attribute('aria-pressed', 'false', timeout=CONTROL_MS)

        clear = self.page.get_by_role('button', name=re.compile(r'^(?:Clear prompt|清除提示|清空提示词)$'))
        if await clear.is_visible():
            await clear.click(timeout=CONTROL_MS)

        await self.settings.click(timeout=CONTROL_MS)
        await self._select_radio(IMAGE_MODE)
        model = request.get('model')
        if model:
            await self._select_model(model)
        ratio = request.get('aspect_ratio')
        if ratio:
            await self._select_ratio(ratio)
        await self._select_radio(f"x{request['count']}")
        if model:
            family = self.page.get_by_role('button', name=MODEL_FAMILY)
            selection = family if await family.is_visible() else self.settings
            if not _model_matches(await selection.inner_text(), model):
                raise RuntimeError(f'Flow settings did not retain model "{model}" for this image.')
        values = {
            'quote': await self._read_visible_credits(CREDIT_QUOTE),
            'remaining': await self._read_visible_credits(CREDIT_BALANCE),
        }
        await self.page.keyboard.press('Escape')
        await self.page.get_by_role('radio', name=IMAGE_MODE).wait_for(state='hidden', timeout=CONTROL_MS)

        ingredients = self.composer.get_by_role('button', name=re.compile(r'^(?:Ingredient|素材)$'))
        await expect(ingredients).to_have_count(0, timeout=CONTROL_MS)
        editor = self.composer.locator('.ProseMirror[contenteditable="true"]').or_(
            self.page.get_by_role('textbox', name='您希望创作什么？', exact=True),
        )
        await editor.fill(request['prompt'], timeout=CONTROL_MS)
        for index, file in enumerate(request['references'], start=1):
            await self._upload_reference(Path(file))
            try:
                await expect(ingredients).to_have_count(index, timeout=CONTROL_MS)
            except AssertionError:
                raise RuntimeError(f'Flow did not mount reference {index} in the prompt composer.') from None
        await expect(self.start).to_be_enabled(timeout=CONTROL_MS)
        self.prepared = True
        return {'project_url': self.address, **{key: number for key, number in values.items() if number is not None}}

    async def submit(self):
        if not self.prepared:
            raise RuntimeError('Flow image composer has not been prepared.')
        if self.submitted:
            raise RuntimeError('Flow generation was already submitted from this page.')
        if self._project_on_page() != self.address:
            raise RuntimeError('Flow left the requested project before submission.')
        self.submitted = True
        await self.start.click(timeout=CONTROL_MS)

    async def scan(self, *, include_titles: bool = False) -> dict:
        if self._project_on_page() != self.address:
            raise RuntimeError('Flow left the requested project during image generation.')
        tiles = await self.page.locator(TILES).evaluate_all(r"""
            (tiles, prefix) => tiles.map(tile => {
                const title = tile.getAttribute('aria-label') || '';
                if (title.startsWith(prefix)) return {};
                const failure = tile.querySelector('flow-error-tile');
                if (failure) return {
                    errorId: tile.getAttribute('data-tile-id') || tile.id,
                    reason: (failure.querySelector('.error-message-text')?.innerText || failure.innerText).trim(),
                    title
                };
                const image = tile.querySelector('flow-image-tile img[data-media-id]');
                if (!image) return {};
                const id = image.getAttribute('data-media-id');
                const ready = image.complete && image.naturalWidth > 0 &&
                    !tile.innerText.split('\n').some(line => /^\s*\d+%\s*$/.test(line));
                return ready ? {imageId: id, title: tile.innerText || title} : {pendingId: id};
            })
        """, REFERENCE_PREFIX)
        media, seen_ids, errors = {}, set(), {}
        counters: dict[str, int] = {}
        for tile in tiles:
            image_id = tile.get('imageId')
            pending_id = tile.get('pendingId')
            if image_id and MEDIA_ID.fullmatch(image_id):
                media[image_id] = {'id': image_id}
                if include_titles:
                    media[image_id]['title'] = tile.get('title', '')
            if pending_id and MEDIA_ID.fullmatch(pending_id):
                seen_ids.add(pending_id)
            if reason := tile.get('reason'):
                reason = ' '.join(reason.split())[:500]
                failure_id = tile.get('errorId')
                if not failure_id:
                    signature = hashlib.sha256(f"{tile['title']}\n{reason}".encode()).hexdigest()[:20]
                    counters[signature] = counters.get(signature, 0) + 1
                    failure_id = f'error-{signature}-{counters[signature]}'
                errors[failure_id] = {'id': failure_id, 'reason': reason}
                if include_titles:
                    errors[failure_id]['title'] = tile.get('title', '')
        return {'media': list(media.values()), 'errors': list(errors.values()), 'seen_ids': sorted(seen_ids)}

    async def scan_agent(self, known_ids: set[str]) -> dict:
        snapshot = await self.scan(include_titles=True)
        if await self.page.get_by_role('button', name=AGENT_STOP).filter(visible=True).count():
            return snapshot
        editor = self.page.locator(AGENT_EDITOR).filter(visible=True)
        for item in snapshot['media']:
            if item['id'] in known_ids or SCENE_TAG.search(item['title']):
                continue
            tile = await self._find_tile(item['id'])
            await editor.fill('', timeout=CONTROL_MS)
            await expect(editor).to_have_text('', timeout=CONTROL_MS)
            await tile.hover(timeout=CONTROL_MS)
            await tile.get_by_role('button', name=AGENT_REUSE).click(timeout=CONTROL_MS)
            await expect(editor).not_to_have_text('', timeout=CONTROL_MS)
            item['title'] = await editor.inner_text(timeout=CONTROL_MS)
        return snapshot

    async def _find_tile(self, media_id: str):
        await self.page.locator(TILES).first.wait_for(state='attached', timeout=NAVIGATION_MS)
        tile = self.page.locator(f'{TILES}:has(flow-image-tile img[data-media-id="{media_id}"])')
        for step in range(60):
            if await tile.count() == 1:
                return tile
            if not await self.page.evaluate("""(step) => {
                const grid = document.querySelector('.page-container');
                if (!grid) return false;
                if (step && grid.scrollTop + grid.clientHeight >= grid.scrollHeight - 1) return false;
                grid.scrollTop = step ? grid.scrollTop + Math.max(1, grid.clientHeight * 0.8) : 0;
                return true;
            }""", step):
                break
            # The virtualized list updates on scroll, including when Chrome has another active tab.
            await asyncio.sleep(0.12)
        raise RuntimeError(f'Flow did not find an unambiguous image with media ID {media_id}.')

    async def _collection_entry(self):
        await self.page.locator(TILES).filter(visible=True).first.wait_for(timeout=NAVIGATION_MS)
        shelf = self.page.get_by_role('list', name=COLLECTION_LIST)
        entries = shelf.locator('button.nested-list-item-button').filter(visible=True)
        existing_tiles = self.page.locator(f'{TILES} flow-collection-tile')
        if not await existing_tiles.count() and not await entries.count():
            await self.page.get_by_role('button', name=CREATE_COLLECTION).click(timeout=CONTROL_MS)
            rename = shelf.get_by_role('textbox', name=RENAME_COLLECTION).filter(visible=True)
            await entries.or_(rename).first.wait_for(timeout=CONTROL_MS)
            if await rename.is_visible():
                await rename.press('Enter', timeout=CONTROL_MS)
        try:
            await expect(entries).to_have_count(1, timeout=CONTROL_MS)
        except AssertionError:
            raise RuntimeError('Flow Agent project does not have a single unambiguous collection.') from None
        return entries

    async def _move_into_collection(self, tile, collection):
        await tile.scroll_into_view_if_needed(timeout=CONTROL_MS)
        source = await tile.bounding_box(timeout=CONTROL_MS)
        target = await collection.bounding_box(timeout=CONTROL_MS)
        if source is None or target is None:
            raise RuntimeError('The image or the Flow collection is unavailable for moving.')
        x = source['x'] + source['width'] * .5
        y = source['y'] + source['height'] * .4
        mouse = self.page.mouse
        await mouse.move(x, y)
        await mouse.down()
        try:
            await mouse.move(x + 10, y + 8, steps=4)
            await mouse.move(target['x'] + target['width'] * .5, target['y'] + target['height'] * .5, steps=20)
            await asyncio.sleep(.45)
        finally:
            await mouse.up()
        await tile.wait_for(state='hidden', timeout=CONTROL_MS)

    async def download_collection(self, media: list[dict], directory: Path, stem: str) -> tuple[Path, dict[str, str]]:
        if self._project_on_page() != self.address or self.address is None:
            raise RuntimeError('Flow left the expected Agent project.')
        media_ids = [item['id'] for item in media]
        if not media_ids or any(not re.fullmatch(FLOW_ID, media_id) for media_id in media_ids):
            raise ValueError('Invalid Flow Agent media ID.')
        if not re.fullmatch(r'flow-[a-f0-9]{32}-[0-9]{2}', stem):
            raise ValueError('Invalid Flow collection output name.')
        collection = await self._collection_entry()
        tiles = [self.page.locator(f'{TILES}:has(img[data-media-id="{media_id}"])') for media_id in media_ids]
        for tile in tiles:
            if await tile.count():
                await self._move_into_collection(tile, collection)
        await collection.click(timeout=CONTROL_MS)
        collection_url = re.compile(r'^' + re.escape(self.address) + r'/collection/' + FLOW_ID + r'(?:[?#].*)?$')
        await self.page.wait_for_url(collection_url, timeout=NAVIGATION_MS)
        archive = directory / f'{stem}.zip'
        for attempt in range(2):
            if attempt:
                await self.page.reload(wait_until='domcontentloaded', timeout=NAVIGATION_MS)
            if not collection_url.fullmatch(self.page.url):
                raise RuntimeError('Flow opened a collection outside the expected project.')
            for tile in tiles:
                await tile.wait_for(state='attached', timeout=NAVIGATION_MS)
            more = self.page.locator('flow-more-options-menu').get_by_role('button', name=MORE_OPTIONS).filter(visible=True)
            await more.click(timeout=CONTROL_MS)
            download = self.page.get_by_role('menuitem', name=DOWNLOAD_COLLECTION)
            async with self.page.expect_download(timeout=DOWNLOAD_MS) as started:
                await download.click(timeout=CONTROL_MS)
            await (await started.value).save_as(archive)
            try:
                entries = collection_entries(archive, media_ids)
            except (BadZipFile, RuntimeError, ValueError):
                if attempt:
                    raise
            else:
                return archive, entries
        raise RuntimeError('Flow did not return the original collection ZIP.')

    async def download(self, media_id: str, directory: Path, stem: str) -> Path:
        if not MEDIA_ID.fullmatch(media_id) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', stem):
            raise ValueError('Invalid Flow media ID or output file name.')
        if self._project_on_page() != self.address:
            raise RuntimeError('Flow left the requested project before the image download.')

        menu_item = self.page.get_by_role('menuitem', name=re.compile(r'^(?:Download|下载)$'))
        original = self.page.get_by_role(
            'menuitem', name=re.compile(r'\boriginal\b|原始(?:尺寸|大小|分辨率)|原图', re.IGNORECASE),
        )
        try:
            tile = await self._find_tile(media_id)
            await tile.hover(timeout=CONTROL_MS)
            await tile.get_by_role('button', name=re.compile(r'^(?:More options|更多选项)$')).click(timeout=CONTROL_MS)
            await menu_item.click(timeout=CONTROL_MS)
            async with self.page.expect_download(timeout=DOWNLOAD_MS) as event:
                await original.click(timeout=CONTROL_MS)
            download = await event.value
            with TemporaryDirectory(dir=directory, prefix='.flow-download-') as staging:
                temporary = Path(staging) / 'image.part'
                await asyncio.wait_for(download.save_as(str(temporary)), timeout=DOWNLOAD_MS / 1000)
                return _publish_download(temporary, directory, stem)
        finally:
            with suppress(Error):
                if await original.is_visible() or await menu_item.is_visible():
                    await self.page.keyboard.press('Escape')

