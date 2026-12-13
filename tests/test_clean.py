import asyncio
import json
import struct
import subprocess
import tempfile
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from services.cleaner import clean


def png_chunk(kind, data):
    body = kind + data
    return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))


class CleanTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.source = Path(directory.name) / "upload"

    def test_png_text_manifest_and_pixels(self):
        header = png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        gamma = png_chunk(b"gAMA", struct.pack(">I", 45455))
        image = png_chunk(b"IDAT", zlib.compress(b"\0\x40\x80\xff"))
        end = png_chunk(b"IEND", b"")
        signature = b"\x89PNG\r\n\x1a\n"
        extra = png_chunk(b"tEXt", b"parameters\0AI prompt") + png_chunk(b"caBX", b"fixture")
        self.source.write_bytes(signature + header + gamma + extra + image + end)
        self.assertEqual(clean(self.source).read_bytes(), signature + header + gamma + image + end)

    def test_video_tags_and_multiple_audio_tracks(self):
        subprocess.run([
            "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=size=32x32:rate=5",
            "-f", "lavfi", "-i", "sine=frequency=440", "-f", "lavfi", "-i", "sine=frequency=220",
            "-t", "0.4", "-map", "0:v", "-map", "1:a", "-map", "2:a",
            "-metadata", "comment=AI prompt", "-metadata:s:a:1", "title=AI prompt",
            "-metadata:s:a:1", "language=fra", "-c:v", "mpeg4", "-c:a", "aac", "-f", "matroska",
            self.source,
        ], check=True)
        out = clean(self.source)
        probe = subprocess.check_output([
            "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", out,
        ])
        streams = json.loads(probe)["streams"]
        self.assertEqual([s["codec_type"] for s in streams], ["video", "audio", "audio"])
        self.assertEqual(streams[2]["tags"]["language"], "fra")
        self.assertNotIn(b"AI prompt", probe)


class OfflineApplication:
    def __init__(self, app):
        self.bot = app.bot
        self.bot_data = app.bot_data
        self.tasks = []

    def create_task(self, coroutine, *, update):
        task = asyncio.create_task(coroutine)
        self.tasks.append(task)
        return task

    async def finish(self):
        await asyncio.wait_for(asyncio.gather(*self.tasks), timeout=10)


class BotTest(unittest.IsolatedAsyncioTestCase):
    def test_output_names(self):
        from bot import output_filename

        cleaned = Path("cleaned.jpg")
        for original, expected in [
            (None, "cleaned.jpg"), ("snapshot", "snapshot"),
            ("../Album/عکس روز.JPEG", "عکس روز.JPEG"),
            (r"C:\Album\my.trip.jpg", "my.trip.jpg"),
            ("original-X.png", "original-X.png"),
            ("é" * 126 + ".jpeg", "é" * 125 + ".jpeg"),
        ]:
            with self.subTest(original=original):
                self.assertEqual(output_filename(original, cleaned), expected)

    async def test_parallel_batch_and_stop(self):
        from bot import build_app, media, stop

        app = OfflineApplication(build_app("123456:offline-test", workers=3))
        first_user = SimpleNamespace(application=app, user_data={}, bot=app.bot)
        other_user = SimpleNamespace(application=app, user_data={}, bot=app.bot)
        started = []
        three_running = asyncio.Event()
        release = asyncio.Event()

        async def receive(bot, obj, source, local):
            started.append(obj.file_id)
            if len(started) == 3:
                three_running.set()
            await release.wait()
            source.write_text(obj.file_id)

        async def submit(user, index):
            msg = SimpleNamespace(document=SimpleNamespace(file_size=8, file_id=str(index)),
                                  reply_text=AsyncMock(), reply_document=AsyncMock())
            await media(SimpleNamespace(effective_message=msg), user)
            return msg

        with patch("bot.receive", receive), patch("bot.clean", side_effect=lambda source: source):
            batch = [await submit(first_user, index) for index in range(12)]
            other = await submit(other_user, 12)
            await asyncio.wait_for(three_running.wait(), timeout=2)
            self.assertEqual(len(started), 3)
            await stop(SimpleNamespace(effective_message=batch[0]), first_user)
            new = await submit(first_user, 13)
            release.set()
            await app.finish()

        for message in batch:
            message.reply_document.assert_not_awaited()
            message.reply_text.return_value.edit_text.assert_awaited_once_with("عملیات متوقف شد.")
        self.assertEqual(set(started[3:]), {"12", "13"})
        other.reply_document.assert_awaited_once()
        new.reply_document.assert_awaited_once()
        self.assertFalse(first_user.user_data)
        self.assertFalse(other_user.user_data)

    async def test_storage_waits_for_other_file_to_finish(self):
        from bot import ProcessingCapacity

        capacity = ProcessingCapacity(8)
        cancel = asyncio.Event()
        checked = asyncio.Event()

        def disk_usage(directory):
            checked.set()
            return SimpleNamespace(free=100_000_030)

        async def second_file():
            async with capacity.claim(".", 10, cancel) as acquired:
                self.assertTrue(acquired)

        with patch("bot.shutil.disk_usage", disk_usage):
            async with capacity.claim(".", 10, cancel) as acquired:
                self.assertTrue(acquired)
                checked.clear()
                second = asyncio.create_task(second_file())
                await asyncio.wait_for(checked.wait(), timeout=2)
                self.assertFalse(second.done())
            await asyncio.wait_for(second, timeout=2)
        self.assertEqual(capacity.reserved, 0)

    async def test_document_round_trip(self):
        from bot import build_app, media

        app = OfflineApplication(build_app("123456:offline-test"))
        header = png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        clean_bytes = (b"\x89PNG\r\n\x1a\n" + header
                       + png_chunk(b"IDAT", zlib.compress(bytes(4))) + png_chunk(b"IEND", b""))
        source = clean_bytes[:33] + png_chunk(b"iTXt", b"workflow\0\0\0\0\0prompt") + clean_bytes[33:]

        async def download(destination, **kwargs):
            destination.write_bytes(source)

        async def upload(*, document, filename, disable_content_type_detection, **kwargs):
            self.assertTrue(disable_content_type_detection)
            self.assertEqual(filename, "My.photo.PNG")
            self.assertEqual(document.read(), clean_bytes)

        msg = SimpleNamespace(document=SimpleNamespace(file_size=len(source), file_id="fixture", file_name="My.photo.PNG"),
                              reply_text=AsyncMock(), reply_document=AsyncMock(side_effect=upload))
        remote = SimpleNamespace(download_to_drive=download)
        ctx = SimpleNamespace(application=app, user_data={}, bot=SimpleNamespace(get_file=AsyncMock(return_value=remote)))
        await media(SimpleNamespace(effective_message=msg), ctx)
        await app.finish()
        msg.reply_document.assert_awaited_once()
        msg.reply_text.assert_awaited_once_with("▱▱▱▱ در صف", do_quote=True)
        self.assertEqual(msg.reply_text.return_value.edit_text.await_args.args, ("▰▰▰▰ انجام شد.",))

    async def test_progress_edits_only_during_a_wait(self):
        from telegram.error import TelegramError
        from bot import progress_stage

        status = AsyncMock()
        async with progress_stage(status, "▰▱▱▱ دریافت فایل"):
            pass
        status.edit_text.assert_not_awaited()

        attempted = asyncio.Event()

        async def failed_edit(text):
            attempted.set()
            raise TelegramError("Status message unavailable")

        status.edit_text.side_effect = failed_edit
        with patch("bot.PROGRESS_DELAY", 0.001):
            async with progress_stage(status, "▰▰▱▱ پاک‌سازی"):
                await asyncio.wait_for(attempted.wait(), timeout=2)
        status.edit_text.assert_awaited_once_with("▰▰▱▱ پاک‌سازی")

    async def test_large_video_uses_shared_paths_and_preserves_cached_input(self):
        from bot import build_app, media

        app = OfflineApplication(build_app("123456:offline-test", local=True))
        self.assertTrue(app.bot.local_mode)
        self.assertEqual(app.bot_data["limit_mb"], 2000)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            cached = root / "cached.mkv"
            subprocess.run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=size=640x360:rate=25",
                "-t", "3", "-c:v", "rawvideo", "-metadata", "comment=AI prompt", cached,
            ], check=True)
            size = cached.stat().st_size
            self.assertGreater(size, 20 * 1024 * 1024)
            sent = []

            async def upload(*, document, disable_content_type_detection, **kwargs):
                self.assertTrue(disable_content_type_detection)
                self.assertIsInstance(document, Path)
                self.assertEqual(document.name, "فیلم ۱.MKV")
                self.assertTrue(document.is_relative_to(root))
                self.assertGreater(document.stat().st_size, 20 * 1024 * 1024)
                self.assertNotIn(b"AI prompt", subprocess.check_output([
                    "ffprobe", "-v", "error", "-show_format", document,
                ]))
                sent.append(document)

            obj = SimpleNamespace(file_size=size, file_id="fixture", file_name="فیلم ۱.MKV")
            msg = SimpleNamespace(document=obj, reply_text=AsyncMock(),
                                  reply_document=AsyncMock(side_effect=upload))
            remote = SimpleNamespace(file_path=str(cached))
            bot = SimpleNamespace(get_file=AsyncMock(return_value=remote))
            ctx = SimpleNamespace(application=app, user_data={}, bot=bot)
            with patch("bot.API_ROOT", root):
                await media(SimpleNamespace(effective_message=msg), ctx)
                await app.finish()
            msg.reply_document.assert_awaited_once()
            self.assertFalse(sent[0].exists())
            self.assertEqual(cached.stat().st_size, size)

    async def test_limits_reject_oversized_uploads_before_download(self):
        from bot import build_app, media

        for local, limit, size in [(False, 2000, 21 * 1024 * 1024), (True, 2000, 2_000_000_001),
                                   (True, 100, 100_000_001)]:
            app = build_app("123456:offline-test", local=local, limit_mb=limit)
            msg = SimpleNamespace(document=SimpleNamespace(file_size=size), reply_text=AsyncMock())
            ctx = SimpleNamespace(application=app, user_data={}, bot=AsyncMock())
            await media(SimpleNamespace(effective_message=msg), ctx)
            ctx.bot.get_file.assert_not_awaited()
            self.assertIn(str(limit if local else 20), msg.reply_text.await_args.args[0])
