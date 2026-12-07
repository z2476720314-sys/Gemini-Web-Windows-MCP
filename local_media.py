import asyncio
import sys
from pathlib import Path


IMAGE_EXTENSIONS = {'.bmp', '.gif', '.jpeg', '.jpg', '.png', '.tif', '.tiff', '.webp'}
PAGE_TEXT_LIMIT = 8000
MEDIA_LIBRARIES = Path(__file__).resolve().parent / '.runtime' / 'media-libs'
if MEDIA_LIBRARIES.is_dir():
    sys.path.append(str(MEDIA_LIBRARIES))


def _pdf_text(path: Path, start_page: int, page_count: int) -> dict:
    from pypdf import PdfReader

    with path.open('rb') as stream:
        document = PdfReader(stream)
        if document.is_encrypted:
            raise ValueError('Unlock the PDF before extracting its text.')
        total = len(document.pages)
        if start_page > total:
            raise ValueError(f'This PDF has {total} page(s).')
        end = min(total, start_page + page_count - 1)
        pages = []
        for number in range(start_page, end + 1):
            text = document.pages[number - 1].extract_text().strip()
            pages.append({'page': number, 'text': text[:PAGE_TEXT_LIMIT], 'truncated': len(text) > PAGE_TEXT_LIMIT})
    return {'kind': 'pdf_text', 'total_pages': total, 'pages': pages,
            'next_page': end + 1 if end < total else None}


async def _image_text(path: Path, language: str | None) -> dict:
    from winrt.windows.globalization import Language
    from winrt.windows.graphics.imaging import (
        BitmapAlphaMode, BitmapDecoder, BitmapPixelFormat, BitmapTransform, ColorManagementMode, ExifOrientationMode,
    )
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage import FileAccessMode, StorageFile
    from winrt.windows.storage.streams import IRandomAccessStream  # noqa: F401 - register the WinRT stream interface

    available = list(OcrEngine.available_recognizer_languages)
    if language:
        engine = OcrEngine.try_create_from_language(Language(language))
    else:
        engine = OcrEngine.try_create_from_user_profile_languages()
        if engine is None and available:
            engine = OcrEngine.try_create_from_language(available[0])
    if engine is None:
        tags = ', '.join(item.language_tag for item in available) or 'none'
        raise ValueError(f'Windows OCR has no matching language. Installed languages: {tags}.')

    source = await StorageFile.get_file_from_path_async(str(path))
    stream = await source.open_async(FileAccessMode.READ)
    try:
        decoder = await BitmapDecoder.create_async(stream)
        width, height = decoder.pixel_width, decoder.pixel_height
        scale = min(1, min(4096, OcrEngine.max_image_dimension) / max(width, height))
        transform = BitmapTransform()
        transform.scaled_width = max(1, int(width * scale))
        transform.scaled_height = max(1, int(height * scale))
        bitmap = await decoder.get_software_bitmap_async(
            BitmapPixelFormat.BGRA8, BitmapAlphaMode.IGNORE, transform,
            ExifOrientationMode.RESPECT_EXIF_ORIENTATION, ColorManagementMode.DO_NOT_COLOR_MANAGE,
        )
        try:
            result = await engine.recognize_async(bitmap)
            text = result.text.strip()
        finally:
            bitmap.close()
    finally:
        stream.close()
    return {'kind': 'image_ocr', 'language': engine.recognizer_language.language_tag,
            'text': text[:PAGE_TEXT_LIMIT], 'truncated': len(text) > PAGE_TEXT_LIMIT}


async def inspect_media(path: Path, start_page: int = 1, page_count: int = 1, language: str | None = None) -> dict:
    suffix = path.suffix.casefold()
    if suffix == '.pdf':
        return await asyncio.to_thread(_pdf_text, path, start_page, page_count)
    if suffix in IMAGE_EXTENSIONS:
        return await _image_text(path, language)
    raise ValueError('Choose a PDF or a supported image format.')
