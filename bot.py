import os
import shutil
import logging
import json
from dotenv import load_dotenv

from services.metadata import analyze_metadata
from services.video import remove_metadata
from services.image import clean_image_metadata

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler, 
    filters
)

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
TEMP_DIR = "temp"
MAX_FILE_SIZE_BYTES = 50 * 1024 * 1024  # 50 MB Telegram Bot API limit

# Configure Logging (Console + File)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("bot.log", encoding="utf-8")
    ]
)
logger = logging.getLogger("VideoCleanerBot")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    logger.info(f"User {user.id} (@{user.username}) triggered /start")
    await update.message.reply_text("سلام! لطفا ویدیو یا تصویر خود را ارسال کنید.")


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    logger.info(f"User {user.id} (@{user.username}) triggered /stop")
    context.user_data["cancel_requested"] = True
    await update.message.reply_text("🛑 عملیات لغو شد.")


def check_ai_metadata(metadata: dict | str) -> tuple[bool, str]:
    if not metadata:
        return False, ""

    if isinstance(metadata, dict):
        metadata_str = json.dumps(metadata).lower()
        c2pa_found = metadata.get("c2pa", False) or "c2pa" in metadata_str
    else:
        metadata_str = str(metadata).lower()
        c2pa_found = "c2pa" in metadata_str

    ai_keywords = [
        "generative", "ai_generated", "midjourney", "sora", 
        "runway", "pika", "firefly", "chatgpt", "c2pa", "stable diffusion", "dall-e"
    ]
    
    found_keywords = [kw for kw in ai_keywords if kw in metadata_str]
    has_ai = c2pa_found or len(found_keywords) > 0

    report = []
    if c2pa_found:
        report.append("📌 *C2PA Manifest Detected:* Provenance data found.")
    
    non_c2pa_keywords = [kw for kw in found_keywords if kw != "c2pa"]
    if non_c2pa_keywords:
        report.append(f"🤖 *AI Signatures Detected:* {', '.join(non_c2pa_keywords)}")

    report_text = "\n".join(report) if report else "موردی یافت نشد."
    return has_ai, report_text


async def handle_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    context.user_data["cancel_requested"] = False
    
    is_image = False

    # 1. Detect media payload type (Video, Photo, or Document)
    if update.message.video:
        media_obj = update.message.video
        file_name = f"{media_obj.file_unique_id}.mp4"
    elif update.message.photo:
        is_image = True
        # Select highest resolution photo standard available
        media_obj = update.message.photo[-1]
        file_name = f"{media_obj.file_unique_id}.jpg"
    elif update.message.document:
        media_obj = update.message.document
        file_name = media_obj.file_name or f"{media_obj.file_unique_id}.bin"
        if file_name.lower().endswith(('.jpg', '.jpeg', '.png', '.webp')):
            is_image = True
    else:
        logger.warning(f"User {user.id} sent unsupported media format.")
        return

    file_size_mb = (media_obj.file_size or 0) / (1024 * 1024)
    logger.info(f"Received media from User {user.id} (@{user.username}) | Name: {file_name} | Size: {file_size_mb:.2f} MB")

    if media_obj.file_size and media_obj.file_size > MAX_FILE_SIZE_BYTES:
        logger.warning(f"File size limit exceeded for User {user.id} ({file_size_mb:.2f} MB > 50 MB)")
        await update.message.reply_text(
            f"❌ حجم فایل بیش از حد مجاز است ({file_size_mb:.1f}MB).\n"
            f"حداکثر حجم قابل دریافت ۵۰ مگابایت می‌باشد."
        )
        return

    file_id = media_obj.file_id
    os.makedirs(TEMP_DIR, exist_ok=True)
    file_path = os.path.join(TEMP_DIR, file_name)
    cleaned_path = os.path.join(TEMP_DIR, f"cleaned_{file_name}")

    status_msg = await update.message.reply_text("در حال دانلود", parse_mode=ParseMode.MARKDOWN)

    try:
        if context.user_data.get("cancel_requested"):
            logger.info(f"Process canceled by User {user.id} before download.")
            await status_msg.edit_text("🛑 عملیات متوقف شد.")
            return

        logger.info(f"Downloading file {file_id} to {file_path}...")
        file = await context.bot.get_file(file_id)
        await file.download_to_drive(file_path, read_timeout=60, write_timeout=60)
        logger.info(f"Successfully downloaded: {file_path}")

        if context.user_data.get("cancel_requested"):
            logger.info(f"Process canceled by User {user.id} after download.")
            await status_msg.edit_text("🛑 عملیات متوقف شد.")
            return

        # Analyze metadata
        logger.info(f"Analyzing metadata for {file_path}...")
        await status_msg.edit_text("پیدا کردن آت آشغالای فایل", parse_mode=ParseMode.MARKDOWN)
        
        metadata = analyze_metadata(file_path)

        has_ai, c2pa_report = check_ai_metadata(metadata)
        logger.info(f"Metadata scan result for {file_name}: has_ai={has_ai}")

        if not has_ai:
            logger.info(f"No AI/C2PA metadata found for {file_name}. Rejecting file.")
            await status_msg.edit_text(
                "⚠️ *خطا:* متادیتای مربوط به AI یا C2PA در این فایل یافت نشد.\n"
                "پردازش لغو شد.",
                parse_mode=ParseMode.MARKDOWN
            )
            return

        if context.user_data.get("cancel_requested"):
            logger.info(f"Process canceled by User {user.id} before cleaning.")
            await status_msg.edit_text("🛑 عملیات متوقف شد.")
            return

        # Cleaning metadata dynamically based on file type
        logger.info(f"Stripping metadata from {file_path} -> {cleaned_path}...")
        await status_msg.edit_text("نظافت کاری", parse_mode=ParseMode.MARKDOWN)
        
        if is_image:
            clean_image_metadata(file_path, cleaned_path)
        else:
            remove_metadata(file_path, cleaned_path)
            
        logger.info(f"Successfully cleaned metadata: {cleaned_path}")

        if context.user_data.get("cancel_requested"):
            logger.info(f"Process canceled by User {user.id} before uploading.")
            await status_msg.edit_text("🛑 عملیات متوقف شد.")
            return

        # Upload cleaned file (Document format)
        logger.info(f"Uploading cleaned file {cleaned_path} to User {user.id}...")
        await status_msg.edit_text("ارسال خدمت شریف", parse_mode=ParseMode.MARKDOWN)

        caption_text = (
            "✨استاد خدمت شما\n\n"
            f"📋 *گزارش متادیتا (C2PA/AI):*\n{c2pa_report}"
        )

        with open(cleaned_path, "rb") as doc_file:
            await update.message.reply_document(
                document=doc_file,
                filename=f"cleaned_{file_name}",
                caption=caption_text,
                parse_mode=ParseMode.MARKDOWN
            )
        
        logger.info(f"Successfully sent file back to User {user.id}")
        await status_msg.delete()

    except InterruptedError:
        logger.info(f"Operation interrupted for User {user.id}")
        await status_msg.edit_text("🛑 عملیات توسط کاربر متوقف شد.")

    except Exception as e:
        logger.error(f"Error handling file for User {user.id}: {e}", exc_info=True)
        await status_msg.edit_text(f"❌ خطایی رخ داد: {str(e)}")

    finally:
        for p in [file_path, cleaned_path]:
            if os.path.exists(p):
                try:
                    os.remove(p)
                    logger.info(f"Cleaned up temp file: {p}")
                except OSError as err:
                    logger.error(f"Failed to delete temp file {p}: {err}")


def main():
    logger.info("Initializing Telegram Bot Application...")
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("stop", stop))

    # Handlers for both Video and Photo/Image formats
    app.add_handler(MessageHandler(filters.VIDEO, handle_media))
    app.add_handler(MessageHandler(filters.PHOTO, handle_media))
    app.add_handler(MessageHandler(filters.Document.IMAGE, handle_media))
    app.add_handler(MessageHandler(filters.Document.VIDEO, handle_media))

    logger.info("🚀 Bot started successfully and listening for updates.")
    app.run_polling()


if __name__ == "__main__":
    main()