"""MediaDownloader cancellation behavior tests."""

import asyncio
import importlib.util
import os
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


def load_downloader_module():
    path = Path(__file__).resolve().parents[1] / "core" / "downloader.py"
    spec = importlib.util.spec_from_file_location("test_downloader_module", path)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_download_media_propagates_cancellation(tmp_path):
    module = load_downloader_module()
    client = MagicMock()
    client.is_connected.return_value = True
    client.download_media = AsyncMock(side_effect=asyncio.CancelledError())
    downloader = module.MediaDownloader(client, tmp_path)

    msg = MagicMock()
    msg.id = 5300
    msg.media = object()
    msg.sticker = False
    msg.photo = object()
    msg.video = None
    msg.audio = None
    msg.voice = None
    msg.file = None

    with pytest.raises(asyncio.CancelledError):
        await downloader.download_media(msg)

    assert (
        client.download_media.await_args.kwargs["file"] == downloader.download_cache_dir
    )


@pytest.mark.asyncio
async def test_download_media_timeout_retries_and_returns(tmp_path):
    module = load_downloader_module()
    client = MagicMock()
    client.is_connected.return_value = True

    async def hangs_forever(*args, **kwargs):
        await asyncio.Event().wait()

    client.download_media = AsyncMock(side_effect=hangs_forever)
    downloader = module.MediaDownloader(
        client, tmp_path, download_timeout_sec=0.01, retry_delay_sec=0
    )

    msg = MagicMock()
    msg.id = 5400
    msg.media = object()
    msg.sticker = False
    msg.photo = None
    msg.video = object()
    msg.audio = None
    msg.voice = None
    msg.file = MagicMock()

    result = await asyncio.wait_for(downloader.download_media(msg), timeout=1)

    assert result == []
    assert client.download_media.await_count == 3


def test_download_timeout_scales_with_file_size(tmp_path):
    module = load_downloader_module()
    downloader = module.MediaDownloader(MagicMock(), tmp_path)

    assert (
        downloader._download_timeout(MagicMock(file=MagicMock(size=2 * 1024**2))) == 30
    )
    assert (
        downloader._download_timeout(MagicMock(file=MagicMock(size=25 * 1024**2))) == 90
    )
    assert (
        downloader._download_timeout(MagicMock(file=MagicMock(size=500 * 1024**2)))
        == 300
    )


def test_cleanup_stale_download_files_keeps_recent_files(tmp_path):
    import os

    module = load_downloader_module()
    now = 10_000.0
    downloader = module.MediaDownloader(
        MagicMock(), tmp_path, cache_retention_seconds=60
    )
    downloader.download_cache_dir.mkdir()
    stale = downloader.download_cache_dir / "stale.bin"
    recent = downloader.download_cache_dir / "recent.bin"
    stale.write_bytes(b"old")
    recent.write_bytes(b"new")
    os.utime(stale, (now - 61, now - 61))
    os.utime(recent, (now - 59, now - 59))

    assert downloader.cleanup_stale_files(now=now) == 1
    assert not stale.exists()
    assert recent.exists()


def test_download_cache_rejects_symlink_root(tmp_path):
    module = load_downloader_module()
    downloader = module.MediaDownloader(MagicMock(), tmp_path)
    target = tmp_path / "outside"
    target.mkdir()
    downloader.download_cache_dir.symlink_to(target, target_is_directory=True)

    assert downloader.cleanup_stale_files(now=10_000.0) == 0
    assert downloader._cache_dir_is_safe() is False
    assert module.MediaDownloader.DOWNLOAD_CACHE_DIR == "telegram_download"


@pytest.fixture(params=["outside", "inside"])
def junction_cache(tmp_path, request):
    if os.name != "nt":
        pytest.skip("Windows junction regression")
    import _winapi

    data_dir = tmp_path / "plugin_data"
    data_dir.mkdir()
    target = (tmp_path if request.param == "outside" else data_dir) / "unrelated"
    target.mkdir()
    link = data_dir / "telegram_download"
    _winapi.CreateJunction(str(target), str(link))
    try:
        yield data_dir, target
    finally:
        # Remove only the directory entry, never traverse the junction target.
        assert link.parent.resolve().is_relative_to(tmp_path.resolve())
        link.rmdir()


def test_cleanup_rejects_junction_without_deleting_target_files(junction_cache):
    data_dir, target = junction_cache
    sentinel = target / "keep.bin"
    sentinel.write_bytes(b"unrelated data")
    os.utime(sentinel, (0, 0))
    downloader = load_downloader_module().MediaDownloader(MagicMock(), data_dir)

    assert downloader.cleanup_stale_files(now=100_000) == 0
    assert sentinel.read_bytes() == b"unrelated data"


@pytest.mark.asyncio
async def test_download_rejects_junction_without_writing_target(junction_cache):
    data_dir, target = junction_cache
    client = MagicMock()

    async def write_download(msg, *, file, progress_callback):
        path = file / "photo.jpg"
        path.write_bytes(b"download")
        return str(path)

    client.download_media = write_download
    downloader = load_downloader_module().MediaDownloader(client, data_dir)
    msg = SimpleNamespace(
        id=1,
        media=object(),
        sticker=False,
        photo=object(),
        video=None,
        audio=None,
        voice=None,
        file=None,
    )

    assert await downloader.download_media(msg) == []
    assert list(target.iterdir()) == []


def test_cleanup_rejects_cache_path_outside_plugin_data(tmp_path):
    data_dir = tmp_path / "plugin_data"
    data_dir.mkdir()
    outside = tmp_path / "unrelated"
    outside.mkdir()
    sentinel = outside / "keep.bin"
    sentinel.write_bytes(b"unrelated data")
    os.utime(sentinel, (0, 0))
    downloader = load_downloader_module().MediaDownloader(MagicMock(), data_dir)
    downloader.download_cache_dir = outside

    assert downloader.cleanup_stale_files(now=100_000) == 0
    assert sentinel.exists()


def _image_bytes(image) -> bytes:
    """Serialize a Pillow image as PNG bytes.

    Args:
        image: Pillow image to serialize.

    Returns:
        PNG-encoded image bytes.
    """
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.asyncio
async def test_contains_qr_code_detects_qr_image(tmp_path):
    import zxingcpp
    from PIL import Image

    module = load_downloader_module()
    barcode = zxingcpp.create_barcode(
        "https://example.com", zxingcpp.BarcodeFormat.QRCode
    )
    # zxing-cpp API differs by version:
    # - older/CI wheels: to_image(scale=...)
    # - newer: to_image(size_hint=...)
    try:
        qr_image = barcode.to_image(scale=4)
    except TypeError:
        qr_image = barcode.to_image(size_hint=200)
    # zxing Image exposes __array_interface__; no numpy required.
    image_bytes = _image_bytes(Image.fromarray(qr_image))
    client = MagicMock()
    client.download_media = AsyncMock(return_value=image_bytes)
    downloader = module.MediaDownloader(client, tmp_path)
    msg = SimpleNamespace(id=5401, photo=object())

    assert await downloader.contains_qr_code(msg) is True
    client.download_media.assert_awaited_once_with(msg, file=bytes)


@pytest.mark.asyncio
async def test_contains_qr_code_returns_false_for_plain_image(tmp_path):
    from PIL import Image

    module = load_downloader_module()
    client = MagicMock()
    client.download_media = AsyncMock(
        return_value=_image_bytes(Image.new("RGB", (128, 128), "white"))
    )
    downloader = module.MediaDownloader(client, tmp_path)
    msg = SimpleNamespace(id=5402, photo=object())

    assert await downloader.contains_qr_code(msg) is False


@pytest.mark.asyncio
async def test_contains_qr_code_ignores_non_photo_without_download(tmp_path):
    module = load_downloader_module()
    client = MagicMock()
    client.download_media = AsyncMock()
    downloader = module.MediaDownloader(client, tmp_path)

    assert (
        await downloader.contains_qr_code(SimpleNamespace(id=5403, photo=None)) is False
    )
    client.download_media.assert_not_awaited()


@pytest.mark.asyncio
async def test_contains_qr_code_fails_open_on_scan_error(tmp_path):
    module = load_downloader_module()
    client = MagicMock()
    client.download_media = AsyncMock(return_value=b"not-an-image")
    downloader = module.MediaDownloader(client, tmp_path)

    assert (
        await downloader.contains_qr_code(SimpleNamespace(id=5404, photo=object()))
        is False
    )


@pytest.mark.asyncio
async def test_contains_qr_code_decodes_supplied_image_without_downloading(tmp_path):
    import zxingcpp
    from PIL import Image

    module = load_downloader_module()
    barcode = zxingcpp.create_barcode(
        "https://example.com", zxingcpp.BarcodeFormat.QRCode
    )
    try:
        qr_image = barcode.to_image(scale=4)
    except TypeError:
        qr_image = barcode.to_image(size_hint=200)
    image_bytes = _image_bytes(Image.fromarray(qr_image))
    client = MagicMock()
    client.download_media = AsyncMock()
    downloader = module.MediaDownloader(client, tmp_path)
    msg = SimpleNamespace(id=5405, photo=object())

    assert await downloader.contains_qr_code(msg, image_bytes=image_bytes) is True
    client.download_media.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "file_ext", "expected_ext"),
    [
        (b"\x89PNG\r\n\x1a\npayload", ".jpg", ".png"),
        (b"GIF89apayload", ".png", ".gif"),
        (b"RIFF\x00\x00\x00\x00WEBPpayload", ".png", ".webp"),
        (b"\xff\xd8\xff\xe0payload", ".png", ".jpg"),
        (b"other-bytes", ".webp", ".webp"),
        (b"other-bytes", "", ".jpg"),
    ],
)
async def test_download_media_materializes_prefetched_image_by_magic_or_ext(
    tmp_path, payload, file_ext, expected_ext
):
    module = load_downloader_module()
    client = MagicMock()
    client.download_media = AsyncMock(
        side_effect=AssertionError("cached image must not hit Telegram again")
    )
    downloader = module.MediaDownloader(client, tmp_path, retry_delay_sec=0)
    msg = SimpleNamespace(
        id=77,
        media=object(),
        sticker=False,
        photo=object(),
        video=None,
        audio=None,
        voice=None,
        document=None,
        file=SimpleNamespace(ext=file_ext, size=0, mime_type="image/png"),
    )
    downloader.register_prefetched_image(msg, payload)

    files = await downloader.download_media(msg)

    assert len(files) == 1
    path = Path(files[0])
    assert path.suffix == expected_ext
    assert path.read_bytes() == payload
    assert path.parent == downloader.download_cache_dir
    client.download_media.assert_not_awaited()


@pytest.mark.asyncio
async def test_download_media_reuses_prefetched_image_document_and_honors_max_size(
    tmp_path,
):
    module = load_downloader_module()
    client = MagicMock()
    client.download_media = AsyncMock(
        side_effect=AssertionError("prefetched document must not hit Telegram")
    )
    downloader = module.MediaDownloader(client, tmp_path, retry_delay_sec=0)
    payload = b"RIFF\x00\x00\x00\x00WEBPdocument"
    msg = SimpleNamespace(
        id=80,
        media=object(),
        sticker=False,
        photo=None,
        video=None,
        audio=None,
        voice=None,
        document=object(),
        file=SimpleNamespace(ext=".webp", size=len(payload), mime_type="image/webp"),
    )
    downloader.register_prefetched_image(msg, payload)

    files = await downloader.download_media(msg, max_size_mb=1)

    assert len(files) == 1
    path = Path(files[0])
    assert path.suffix == ".webp"
    assert path.read_bytes() == payload
    client.download_media.assert_not_awaited()

    oversized = SimpleNamespace(
        id=81,
        media=object(),
        sticker=False,
        photo=None,
        video=None,
        audio=None,
        voice=None,
        document=object(),
        file=SimpleNamespace(
            ext=".jpg",
            size=2 * 1024 * 1024,
            mime_type="image/jpeg",
        ),
    )
    downloader.register_prefetched_image(oversized, b"\xff\xd8\xffpayload")

    assert await downloader.download_media(oversized, max_size_mb=1) == []
    client.download_media.assert_not_awaited()


@pytest.mark.asyncio
async def test_prefetched_image_cache_uses_unique_paths_and_clears(tmp_path):
    module = load_downloader_module()
    client = MagicMock()
    client.is_connected.return_value = True
    client.download_media = AsyncMock(return_value=None)
    downloader = module.MediaDownloader(
        client, tmp_path, retry_delay_sec=0
    )
    msg = SimpleNamespace(
        id=78,
        media=object(),
        sticker=False,
        photo=object(),
        video=None,
        audio=None,
        voice=None,
        document=None,
        file=SimpleNamespace(ext=".jpg", size=0, mime_type="image/jpeg"),
    )

    downloader.register_prefetched_image(msg, b"one")
    first_files = await downloader.download_media(msg)
    downloader.register_prefetched_image(msg, b"two")
    second_files = await downloader.download_media(msg)

    assert len(first_files) == 1
    assert len(second_files) == 1
    assert first_files != second_files
    assert Path(first_files[0]).read_bytes() == b"one"
    assert Path(second_files[0]).read_bytes() == b"two"

    sentinel = SimpleNamespace(
        id=79,
        media=object(),
        sticker=False,
        photo=object(),
        video=None,
        audio=None,
        voice=None,
        document=None,
        file=SimpleNamespace(ext=".jpg", size=0, mime_type="image/jpeg"),
    )
    downloader.register_prefetched_image(sentinel, b"sentinel")
    downloader.clear_prefetched_images()

    assert await downloader.download_media(sentinel) == []
    assert client.download_media.await_count == 3
