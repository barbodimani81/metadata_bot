import argparse
import asyncio
import logging
import os
import re
import shutil
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir

from telegram import Bot, Update
from telegram.error import RetryAfter, TelegramError
from telegram.ext import Application, BaseRateLimiter, CommandHandler, ContextTypes, MessageHandler, filters

from services.cleaner import clean
from services.metadata import MediaError

API_ROOT = Path("/var/lib/telegram-bot-api")
API_URL = "http://telegram-api:8081"
LOCAL_TIMEOUT = 3600
LOCAL_MAX_MB = 2000
CLOUD_MAX_BYTES = 20 * 1024 * 1024
PROGRESS_DELAY = 2
logger = logging.getLogger(__name__)


class TelegramBackoff(BaseRateLimiter):
    """Honor Telegram's retry interval when a batch triggers flood control."""

    def __init__(self):
        self.retry_at = 0.0

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def process_request(self, callback, args, kwargs, endpoint, data, rate_limit_args):
        loop = asyncio.get_running_loop()
        while True:
            delay = self.retry_at - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
                continue
            try:
                return await callback(*args, **kwargs)
            except RetryAfter as exc:
                interval = exc.retry_after
                seconds = interval.total_seconds() if isinstance(interval, timedelta) else interval
                self.retry_at = max(self.retry_at, loop.time() + seconds + 0.1)


class ProcessingCapacity:
    def __init__(self, workers):
        if workers < 1:
            raise ValueError("MAX_CONCURRENT_FILES must be positive")
        self.workers = workers
        self.active = 0
        self.changed = asyncio.Condition()
        self.reserved = 0

    @asynccontextmanager
    async def claim(self, directory, size, cancel):
        required = 3 * size
        acquired = False
        async with self.changed:
            while not cancel.is_set():
                if self.active >= self.workers:
                    await self.changed.wait()
                    continue
                free = shutil.disk_usage(directory).free
                if free >= self.reserved + required + 100_000_000:
                    self.reserved += required
                    self.active += 1
                    acquired = True
                    break
                if not self.reserved:
                    break
                await self.changed.wait()
        try:
            yield acquired
        finally:
            if acquired:
                async with self.changed:
                    self.reserved -= required
                    self.active -= 1
                    self.changed.notify_all()


def help_text(limit_mb: int) -> str:
    return ("برای حفظ کیفیت اصلی، تصویر یا ویدیو را به صورت فایل بفرستید. "
            f"حداکثر حجم {limit_mb} مگابایت است. "
            "فرمت‌ها: JPEG، PNG، WebP، MP4، M4V، MOV، MKV و WebM.")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(help_text(context.application.bot_data["limit_mb"]))


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    jobs = tuple(context.user_data.get("jobs", ()))
    for cancel in jobs:
        cancel.set()
    if jobs:
        changed = context.application.bot_data["capacity"].changed
        async with changed:
            changed.notify_all()
    await update.effective_message.reply_text("لغو" if jobs else "یچیزی بفرست استاد")


async def receive(bot: Bot, obj, source: Path, local: bool) -> None:
    if local:
        # getFile downloads into the API's cache. Leave that file under TDLib's control.
        remote = await bot.get_file(obj.file_id, read_timeout=LOCAL_TIMEOUT)
        path = Path(remote.file_path or "").resolve()
        if not path.is_relative_to(API_ROOT) or not path.is_file():
            raise MediaError("Missing file in shared Telegram storage")
        source.symlink_to(path)
    else:
        remote = await bot.get_file(obj.file_id)
        await remote.download_to_drive(source, read_timeout=90)
    if source.stat().st_size != obj.file_size:
        raise MediaError("Incomplete or inconsistent download")


async def media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    obj = msg.document or msg.video or (msg.photo[-1] if msg.photo else None)
    if obj is None:
        return
    config = context.application.bot_data
    local = context.application.bot.local_mode
    limit_mb = config["limit_mb"]
    limit_bytes = limit_mb * 1_000_000 if local else CLOUD_MAX_BYTES
    if obj.file_size is None or not 0 < obj.file_size <= limit_bytes:
        await msg.reply_text(f"حجم فایل باید مشخص و حداکثر {limit_mb} مگابایت باشد.")
        return
    cancel = asyncio.Event()
    jobs = context.user_data.setdefault("jobs", set())
    jobs.add(cancel)
    context.application.create_task(process_file(msg, obj, context, cancel), update=update)


async def process_file(msg, obj, context, cancel):
    try:
        status = await msg.reply_text("▱▱▱▱ در صف", do_quote=True)
        try:
            result = await clean_and_send(msg, obj, context, cancel, status)
        except MediaError as exc:
            logger.warning("Media rejected: %s", exc)
            result = "پاک‌سازی این فایل با حفظ کیفیت قابل تأیید نبود. " + help_text(context.application.bot_data["limit_mb"])
        except (OSError, TelegramError):
            logger.warning("File storage or Telegram transfer failed")
            result = "انتقال فایل انجام نشد. لطفاً دوباره تلاش کنید."
    finally:
        jobs = context.user_data["jobs"]
        jobs.remove(cancel)
        if not jobs:
            del context.user_data["jobs"]
    await status.edit_text(result)


def output_filename(original: str | None, cleaned: Path) -> str:
    name = (original or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "_", name)
    if name in {"", ".", ".."}:
        return cleaned.name
    if len(name.encode()) <= 255:
        return name
    stem, extension = os.path.splitext(name)
    if len(extension.encode()) >= 255:
        extension = cleaned.suffix
    budget = 255 - len(extension.encode())
    stem = stem.encode()[:budget].decode(errors="ignore")
    return stem + extension


@asynccontextmanager
async def progress_stage(status, text):
    finished = asyncio.Event()

    async def show_if_waiting():
        try:
            await asyncio.wait_for(finished.wait(), timeout=PROGRESS_DELAY)
            return
        except asyncio.TimeoutError:
            pass
        try:
            await status.edit_text(text)
        except TelegramError:
            logger.debug("Could not update progress", exc_info=True)

    reporter = asyncio.create_task(show_if_waiting())
    try:
        yield
    finally:
        finished.set()
        await reporter


async def clean_and_send(msg, obj, context, cancel, status):
    local = context.application.bot.local_mode
    root = API_ROOT if local else gettempdir()
    async with context.application.bot_data["capacity"].claim(root, obj.file_size, cancel) as acquired:
        if cancel.is_set():
            return "عملیات متوقف شد."
        if not acquired:
            return "فضای کافی روی سرور موجود نیست. لطفاً بعداً تلاش کنید."
        with TemporaryDirectory(dir=root, prefix="clean-") as directory:
            source = Path(directory) / "upload"
            async with progress_stage(status, "▰▱▱▱ دریافت فایل"):
                await receive(context.bot, obj, source, local)
            if cancel.is_set():
                return "عملیات متوقف شد."
            async with progress_stage(status, "▰▰▱▱ پاک‌سازی"):
                cleaned = await asyncio.to_thread(clean, source)
            if cancel.is_set():
                return "عملیات متوقف شد."
            filename = output_filename(getattr(obj, "file_name", None), cleaned)
            caption = "ورژن نهایی"
            if not msg.document:
                caption += "؛ برای کیفیت فایل اصلی، آن را به صورت File / Document بفرستید."
            if local and cleaned.stat().st_size > LOCAL_MAX_MB * 1_000_000:
                return "حجم خروجی از سقف ارسال تلگرام بیشتر است."
            async with progress_stage(status, "▰▰▰▱ ارسال فایل"):
                if local:
                    # PTB sends a file URI to the API server without buffering the media in RAM.
                    cleaned = cleaned.rename(cleaned.with_name(filename))
                    await msg.reply_document(document=cleaned, caption=caption, do_quote=True,
                                             disable_content_type_detection=True,
                                             read_timeout=LOCAL_TIMEOUT, write_timeout=LOCAL_TIMEOUT)
                else:
                    with cleaned.open("rb") as upload:
                        await msg.reply_document(document=upload, filename=filename, caption=caption, do_quote=True,
                                                 disable_content_type_detection=True, read_timeout=90, write_timeout=90)
    return "▰▰▰▰ انجام شد."


def build_app(token: str, *, local: bool = False, limit_mb: int = LOCAL_MAX_MB,
              workers: int | None = None) -> Application:
    builder = Application.builder().token(token).pool_timeout(None).rate_limiter(TelegramBackoff())
    if local:
        if not 1 <= limit_mb <= LOCAL_MAX_MB:
            raise ValueError("MAX_FILE_MB must be between 1 and 2000")
        builder.base_url(f"{API_URL}/bot").base_file_url(f"{API_URL}/file/bot").local_mode(True)
    app = builder.build()
    app.bot_data["limit_mb"] = limit_mb if local else 20
    app.bot_data["capacity"] = ProcessingCapacity(max(2, os.cpu_count() or 1) if workers is None else workers)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("stop", stop))
    app.add_handler(MessageHandler(filters.Document.ALL | filters.PHOTO | filters.VIDEO, media))
    return app


async def logout_cloud(token: str):
    async with Bot(token) as bot:
        if not await bot.log_out():
            raise SystemExit("Cloud logout failed.")
    print("Cloud logout complete. Start the local Bot API now.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--logout-cloud", action="store_true",
                        help="Log out once before migrating a hosted bot to the local server")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token or token == "replace_me":
        raise SystemExit("Set BOT_TOKEN in .env to the token from BotFather.")
    if args.logout_cloud:
        asyncio.run(logout_cloud(token))
        return
    local = os.environ.get("LOCAL_BOT_API") == "1"
    limit_mb = int(os.environ.get("MAX_FILE_MB", LOCAL_MAX_MB)) if local else 20
    workers = os.environ.get("MAX_CONCURRENT_FILES")
    build_app(token, local=local, limit_mb=limit_mb, workers=int(workers) if workers else None).run_polling()


if __name__ == "__main__":
    main()
