import base64
import os
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from urllib.parse import urlsplit

from flow_browser import FlowBrowser, FlowPage, _publish_download, project_address

PROJECT = 'https://flow.google.com/project/68b77c3d-6a47-4102-b339-c339c8c65be8'
PNG = bytes.fromhex(
    '89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489'
    '0000000d49444154789c63606060f80f00010401005fe5c34b0000000049454e44ae426082'
)


class FlowLocalTests(TestCase):
    def test_only_known_https_project_routes_are_accepted(self):
        self.assertEqual(project_address(PROJECT + '?hl=zh-CN'), PROJECT)
        self.assertEqual(project_address(PROJECT.replace('flow.google.com', 'labs.google/fx/tools/flow')), PROJECT)
        project = urlsplit(PROJECT)
        invalid_userinfo = project._replace(netloc=f"fixture-user@{project.netloc}").geturl()
        for invalid in (
            PROJECT.replace('https:', 'http:'),
            PROJECT.replace('flow.google.com', 'flow.google.com.evil.test'),
            invalid_userinfo,
            PROJECT + '/edit/123',
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                project_address(invalid)

    def test_a_download_can_be_recovered_after_the_file_was_already_published(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            original = directory / 'download.part'
            original.write_bytes(PNG)
            target = directory / 'flow-image.png'
            target.write_bytes(PNG)
            self.assertEqual(_publish_download(original, directory, 'flow-image'), target)
            target.write_bytes(b'mismatched file')
            with self.assertRaises(FileExistsError):
                _publish_download(original, directory, 'flow-image')
            self.assertEqual(target.read_bytes(), b'mismatched file')


# The fixture serves only intercepted, synthetic Flow pages in an isolated Chrome.
PAGE = """
<html><body>
<flow-project-page>
  <button onclick="throw new Error('Project settings clicked')">设置</button>
  <flow-prompt-box>
    <div class="ProseMirror" role="textbox" contenteditable="true"></div>
    <button aria-label="Settings trigger" onclick="settings.hidden = !settings.hidden">Video</button>
    <button aria-label="Start generation" onclick="send()">Send</button>
    <button aria-label="Add ingredients to the prompt box" onclick="picker.hidden=false">Ingredients</button>
    <button aria-label="Flow Agent" aria-pressed="true" onclick="this.ariaPressed='false'">Agent</button>
  </flow-prompt-box>
  <div id="settings" hidden>
    <label><input type="radio" name="kind" onclick="showImage()">Image</label>
    <label><input type="radio" name="kind" checked>Video</label>
    <button aria-label="Select model family" onclick="models.hidden = !models.hidden">Nano Banana 2.1</button>
    <div id="models" hidden role="menu">
      <button role="menuitem" onclick="pickModel(this)">Nano Banana 3</button>
      <button role="menuitem" onclick="pickModel(this)">Nano Banana 2 Lite</button>
    </div>
    <button aria-label="Aspect ratio: 16:9" onclick="ratios.hidden = !ratios.hidden">Ratio</button>
    <div id="ratios" hidden role="menu">
      <button role="menuitemradio" onclick="pickRatio('1:1')">1:1 Square</button>
      <button role="menuitemradio" onclick="pickRatio('21:9')">21:9 Wide</button>
    </div>
    <label><input type="radio" name="count" checked>x1</label>
    <label><input type="radio" name="count">x2</label>
    <a href="#quote">0 credits</a>
  </div>
</flow-project-page>
<div class="page-container">
  <flow-grid-tile-container aria-label="Old media">
    <flow-image-tile><img data-media-id="old" src="/image.png"></flow-image-tile>
  </flow-grid-tile-container>
  <flow-grid-tile-container aria-label="Previously failed" data-tile-id="old-failure">
    <flow-error-tile><div class="error-message-text">Old Flow failure</div></flow-error-tile>
  </flow-grid-tile-container>
</div>
<div id="actions" hidden role="menu"><button role="menuitem" onclick="original.hidden = false">Download</button></div>
<div id="original" hidden role="menu">
  <a role="menuitem" href="data:image/png;base64,SYNTHETIC_PNG" download="tile.png">1K Original size</a>
  <a role="menuitem" href="data:text/plain,wrong" download="upscale.png">4K Upscaled</a>
</div>
<button aria-label="Add media menu" onclick="uploadMenu.hidden=false">Media</button>
<div id="uploadMenu" role="menu" hidden>
  <button role="menuitem" onclick="document.querySelector('#upload').click();uploadMenu.hidden=true">Upload</button>
</div>
<input id="upload" type="file" hidden onchange="addUploadedFile(this.files[0])">
<div id="picker" role="listbox" aria-label="Asset list" hidden></div>
<button id="attach" hidden onclick="attachToPrompt()">Add to prompt</button>
<script>
let clicks = 0;
let acceptReference = true;
const uploaded = [];
let selectedReference;
const models = document.querySelector('#models');
const settings = document.querySelector('#settings');
const ratios = document.querySelector('#ratios');
const trigger = document.querySelector('[aria-label="Settings trigger"]');
const family = document.querySelector('[aria-label="Select model family"]');
function showImage() { trigger.textContent = family.textContent; }
function pickModel(button) {
  family.textContent = button.textContent;
  trigger.textContent = button.textContent;
  models.hidden = true;
}
function pickRatio(ratio) {
  document.querySelector('[aria-label^="Aspect ratio:"]').ariaLabel = 'Aspect ratio: ' + ratio;
  ratios.hidden = true;
  if (ratio === '21:9') {
    family.hidden = true;
    trigger.textContent = 'Nano Banana 2.1';
  }
}
function addUploadedFile(file) {
  uploaded.push(file.name);
  document.querySelector('.page-container').insertAdjacentHTML('afterbegin',
    '<flow-grid-tile-container aria-label="' + file.name + '"><flow-image-tile>' +
    '<img data-media-id="uploaded-' + uploaded.length + '" src="/image.png">' +
    '</flow-image-tile></flow-grid-tile-container>');
  picker.innerHTML += '<button role="option" onclick="selectedReference=this.textContent;attach.hidden=false">' +
    file.name + '</button>';
}
function attachToPrompt() {
  if (acceptReference) {
    document.querySelector('flow-prompt-box').insertAdjacentHTML('beforeend',
      '<button aria-label="Ingredient">' + selectedReference + '</button>');
  }
  picker.hidden = true;
  attach.hidden = true;
}
function send() {
  clicks++;
  document.querySelector('.page-container').insertAdjacentHTML('afterbegin',
    '<flow-grid-tile-container aria-label="Finished"><flow-image-tile>' +
    '<img data-media-id="fresh" src="/image.png"><button aria-label="More options" ' +
    'onclick="actions.hidden=false">…</button></flow-image-tile></flow-grid-tile-container>' +
    '<flow-grid-tile-container aria-label="Failed" data-tile-id="new-failure">' +
    '<flow-error-tile><div class="error-message-text">Flow declined this prompt.</div></flow-error-tile>' +
    '</flow-grid-tile-container>' +
    '<flow-grid-tile-container aria-label="Video"><flow-video-tile><video data-media-id="video"></video>' +
    '</flow-video-tile></flow-grid-tile-container>' +
    '<flow-grid-tile-container aria-label="Pending"><flow-image-tile>' +
    '<img data-media-id="pending" src="/image.png">20%</flow-image-tile></flow-grid-tile-container>');
}
document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape') {
    settings.hidden = true;
    actions.hidden = true;
    original.hidden = true;
  }
});
</script>
""".replace('SYNTHETIC_PNG', base64.b64encode(PNG).decode())


@asynccontextmanager
async def synthetic_chrome(*, localized=False):
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            executable_path=os.environ['FLOW_TEST_CHROME'],
            args=['--host-resolver-rules=MAP * ~NOTFOUND', '--no-proxy-server'],
        )
        try:
            context = await browser.new_context(accept_downloads=True)

            async def intercept(route):
                if route.request.url == 'https://flow.google.com/?hl=en':
                    new_project = '新建项目' if localized else 'New project'
                    await route.fulfill(
                        content_type='text/html; charset=utf-8',
                        body=f'<button onclick="location.href={PROJECT!r}">{new_project}</button>',
                    )
                elif route.request.url.startswith(PROJECT):
                    page = PAGE
                    if localized:
                        for original, translated in (
                            ('Settings trigger', '设置触发器'),
                            ('Start generation', '开始生成'),
                            ('Flow Agent', 'Flow 智能体'),
                            ('role="textbox"', 'role="textbox" aria-label="您希望创作什么？"'),
                            ('>Image<', '>图片<'),
                            ('>Video<', '>视频<'),
                            ('Select model family', '选择模型系列'),
                            ('Aspect ratio:', '宽高比：'),
                            ('0 credits', '0 积分'),
                        ):
                            page = page.replace(original, translated)
                    await route.fulfill(content_type='text/html; charset=utf-8', body=page)
                elif route.request.url == 'https://flow.google.com/image.png':
                    await route.fulfill(content_type='image/png', body=PNG)
                else:
                    await route.abort()

            await context.route('**/*', intercept)
            yield context
        finally:
            await browser.close()


REQUEST = {'prompt': '测试保留换行\n第二行', 'model': 'Nano Banana 3', 'aspect_ratio': '1:1',
           'count': 2, 'references': []}


class FlowBrowserTests(IsolatedAsyncioTestCase):
    async def test_open_leaves_existing_tabs_alone_after_exception(self):
        class FakePage:
            closed = False

            def locator(self, _selector):
                return self

            def get_by_role(self, _role, **_options):
                return self

            async def close(self):
                self.closed = True

        popup, user_tab = FakePage(), FakePage()

        class FakeContext:
            async def new_page(self):
                return popup

        @asynccontextmanager
        async def connected():
            yield FakeContext()

        with self.assertRaisesRegex(RuntimeError, 'test exception'):
            async with FlowBrowser(connected).open(None) as adapter:
                self.assertIsInstance(adapter, FlowPage)
                raise RuntimeError('test exception')
        self.assertTrue(popup.closed)
        self.assertFalse(user_tab.closed)


@skipUnless(os.environ.get('FLOW_TEST_CHROME'), 'set FLOW_TEST_CHROME for the offline browser fixture')
class FlowPageTests(IsolatedAsyncioTestCase):
    async def test_chinese_flow_controls_are_used_for_standard_image_generation(self):
        async with FlowBrowser(lambda: synthetic_chrome(localized=True)).open(None) as adapter:
            details = await adapter.prepare(REQUEST)
            self.assertEqual(details, {'project_url': PROJECT, 'quote': 0})
            self.assertEqual(
                await adapter.page.get_by_role('button', name='Flow 智能体').get_attribute('aria-pressed'), 'false',
            )
            self.assertEqual(
                await adapter.page.get_by_role('textbox', name='您希望创作什么？').inner_text(), REQUEST['prompt'],
            )
            await adapter.submit()
            self.assertEqual(await adapter.page.evaluate('clicks'), 1)

    async def test_configure_scan_click_one_time_and_save_only_original(self):
        async with FlowBrowser(synthetic_chrome).open(None) as adapter:
            details = await adapter.prepare(REQUEST)
            self.assertEqual(details, {'project_url': PROJECT, 'quote': 0})
            self.assertEqual((await adapter.scan())['media'], [{'id': 'old'}])
            await adapter.submit()
            with self.assertRaisesRegex(RuntimeError, 'already'):
                await adapter.submit()
            self.assertEqual(await adapter.page.evaluate('clicks'), 1)
            snapshot = await adapter.scan()
            self.assertEqual(snapshot['media'], [{'id': 'fresh'}, {'id': 'old'}])
            self.assertEqual(snapshot['seen_ids'], ['pending'])
            self.assertEqual(snapshot['errors'], [
                {'id': 'new-failure', 'reason': 'Flow declined this prompt.'},
                {'id': 'old-failure', 'reason': 'Old Flow failure'},
            ])
            with TemporaryDirectory() as destination:
                directory = Path(destination)
                saved = await adapter.download('fresh', directory, 'flow-result')
                self.assertEqual(saved.read_bytes(), PNG)
                self.assertEqual(saved.name, 'flow-result.png')
                self.assertEqual(list(directory.iterdir()), [saved])

    async def test_model_changed_by_aspect_ratio_blocks_submit(self):
        async with FlowBrowser(synthetic_chrome).open(PROJECT) as adapter:
            with self.assertRaisesRegex(RuntimeError, 'Nano Banana 3'):
                await adapter.prepare({**REQUEST, 'aspect_ratio': '21:9'})
            with self.assertRaisesRegex(RuntimeError, 'prepared'):
                await adapter.submit()
            self.assertEqual(await adapter.page.evaluate('clicks'), 0)

    async def test_attaches_each_exact_upload_and_excludes_uploads_from_results(self):
        with TemporaryDirectory() as directory:
            file_one = Path(directory) / 'one' / 'same.png'
            file_two = Path(directory) / 'two' / 'same.png'
            for file in (file_one, file_two):
                file.parent.mkdir()
                file.write_bytes(PNG)
            async with FlowBrowser(synthetic_chrome).open(PROJECT) as adapter:
                await adapter.prepare({**REQUEST, 'references': [file_one, file_two]})
                uploaded = await adapter.page.evaluate('uploaded')
                self.assertEqual(len(set(uploaded)), 2)
                self.assertEqual(
                    await adapter.page.get_by_role('button', name='Ingredient', exact=True).all_inner_texts(), uploaded,
                )
                self.assertEqual(await adapter.page.get_by_role('textbox').inner_text(), REQUEST['prompt'])
                self.assertEqual((await adapter.scan())['media'], [{'id': 'old'}])

    async def test_an_uploaded_but_unmounted_reference_is_never_submitted(self):
        with TemporaryDirectory() as directory:
            reference = Path(directory) / 'reference.png'
            reference.write_bytes(PNG)
            async with FlowBrowser(synthetic_chrome).open(PROJECT) as adapter:
                await adapter.page.evaluate('acceptReference = false')
                with self.assertRaisesRegex(RuntimeError, 'reference 1'):
                    await adapter.prepare({**REQUEST, 'references': [reference]})
                with self.assertRaisesRegex(RuntimeError, 'prepared'):
                    await adapter.submit()
                self.assertEqual(await adapter.page.evaluate('clicks'), 0)

