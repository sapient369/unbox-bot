import os
import asyncio
from contextlib import ExitStack, suppress
from pathlib import Path
from time import monotonic
from services.links import extract_link, media_cache_key
import logging
from aiogram import Router, F, types
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import Message
from config import CHANNEL_USERNAME, PROMO_CAPTION
from services.subscription import check_subscription, get_sub_keyboard
from services.instagram import download_instagram
from services.tiktok import download_tiktok
from services.facebook import download_facebook
from services.twitter import download_twitter
from services.youtube import download_youtube
from services.database import (
    add_user, get_cached_media, get_user_and_global_stats, increment_download, save_cached_media,
)
from services.converter import TELEGRAM_UPLOAD_LIMIT, prepare_video, video_cover

router = Router()


async def update_progress(progress, text):
    if progress:
        # Status edits have a short deadline so a slow edit cannot stall the transfer.
        with suppress(TelegramAPIError, TimeoutError):
            async with asyncio.timeout(1.5):
                await progress.edit_text(text)


async def prepare_with_timing(path):
    prepared = await asyncio.to_thread(prepare_video, path)
    return prepared, monotonic()


async def report_download_error(message, progress, text):
    if progress:
        try:
            await progress.edit_text(text)
            return
        except TelegramBadRequest:
            # The progress message can be removed while the bot downloads.
            pass
    await message.answer(text)


def remove_download(path):
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        logging.warning("Could not remove a temporary media file.", exc_info=True)


async def resend_cached_media(message, cache_key, send_options):
    if cache_key is None:
        return False
    try:
        cached = await asyncio.to_thread(get_cached_media, *cache_key)
    except Exception:
        logging.warning("Khoji media cache read failed.", exc_info=True)
        return False
    if cached is None:
        return False

    file_id, kind, streaming = cached
    if kind == "video" and not streaming:
        # Older fallback uploads could have a stretched Telegram preview.
        return False
    try:
        if kind == "photo":
            await message.answer_photo(photo=file_id, **send_options)
        else:
            await message.answer_video(video=file_id, supports_streaming=streaming, **send_options)
    except TelegramBadRequest as error:
        description = error.message.lower()
        if not any(reason in description for reason in (
            "wrong file", "invalid file id", "invalid file_id", "file reference", "file_reference",
        )):
            raise
        return False
    logging.info("Khoji media sent from the Telegram file cache.")
    return True


async def count_delivery(message, user_id):
    if user_id:
        try:
            increment_download(user_id)
        except Exception:
            logging.exception("Could not count a completed download.")
        await send_stats_post(message, user_id)


# Shaxsiy va umumiy statistikani faqat LICHKADA yuborish
async def send_stats_post(message: Message, user_id: int):
    if message.chat.type != "private":
        return

    try:
        stats = get_user_and_global_stats(user_id)
        stats_text = (
            "📊 <b>Foydalanish statistikasi:</b>\n\n"
            f"👤 <b>Sizning faolligingiz:</b>\n"
            f"📥 Yuklab olgan videolaringiz: <b>{stats['user_downloads']} ta</b>\n\n"
            f"🌐 <b>Umumiy bot statistikasi:</b>\n"
            f"👥 Jami foydalanuvchilar: <b>{stats['total_users']} ta</b>\n"
            f"🚀 Jami yuklab olishlar: <b>{stats['total_downloads']} ta</b>\n\n"
            f"📢 <i>Kanalimizga a'zo bo'ling:</i> @unbox_uzb"
        )
        await message.answer(stats_text, parse_mode="HTML")
    except Exception as e:
        logging.error(f"Statistika yuborishda xatolik: {e}")

@router.message(F.text | F.caption)
async def handle_links(message: Message):
    content = message.text or message.caption or ""
    match = extract_link(content)
    if not match:
        return
    url, platform = match
    received_at = monotonic()

    # Foydalanuvchini bazaga qo'shish
    user_id = message.from_user.id if message.from_user else (message.sender_chat.id if message.sender_chat else 0)
    username = message.from_user.username if message.from_user else (message.sender_chat.title if message.sender_chat else "")

    if user_id:
        add_user(user_id, username)

    # Shaxsiy xabarlarda: obunani tekshirish
    if message.chat.type == "private":
        is_sub = await check_subscription(message.bot, user_id)
        if is_sub is None:
            await message.answer("⚠️ Obunani tekshirib bo‘lmadi. Keyinroq urinib ko‘ring.")
            return
        if not is_sub:
            await message.answer(
                f"⚠️ Videoni yuklab olish uchun avval kanalimizga a'zo bo'ling: {CHANNEL_USERNAME}",
                reply_markup=get_sub_keyboard()
            )
            return

    reply_parameters = types.ReplyParameters(message_id=message.message_id, allow_sending_without_reply=True)
    send_options = {"caption": PROMO_CAPTION, "parse_mode": "HTML", "reply_parameters": reply_parameters}
    bot_id = getattr(message.bot, "id", None)
    cache_key = (bot_id, message.chat.id, media_cache_key(url, platform)) if bot_id else None
    try:
        if await resend_cached_media(message, cache_key, send_options):
            await count_delivery(message, user_id)
            return
    except TelegramAPIError:
        logging.exception("Could not send cached Khoji media.")
        await message.answer("❌ Faylni Telegramga yuborib bo‘lmadi.", reply_parameters=reply_parameters)
        return

    progress = None
    with suppress(TelegramAPIError, TimeoutError):
        async with asyncio.timeout(1.5):
            progress = await message.answer(
                "📥 Fayl manbadan yuklab olinmoqda…", reply_parameters=reply_parameters,
            )

    failure = "❌ Faylni yuklab olib bo‘lmadi. Havola ochiq va to‘g‘ri ekanini tekshiring."
    try:
        with ExitStack() as cleanup:
            started_at = monotonic()
            if platform == "youtube":
                file_path = await download_youtube(url)
            elif platform == "tiktok":
                file_path = await download_tiktok(url)
            elif platform == "facebook":
                file_path = await download_facebook(url)
            elif platform == "twitter":
                file_path = await download_twitter(url)
            else:
                try:
                    file_path = await download_instagram(url)
                except TimeoutError:
                    failure = "⏱️ Instagram videosini yuklab olish vaqti tugadi. Birozdan keyin qayta urinib ko‘ring."
                    raise
            downloaded_at = monotonic()
            cleanup.callback(remove_download, file_path)

            download_seconds = downloaded_at - started_at
            download_status = f"✅ Yuklab olindi ({download_seconds:.1f} soniya)"
            is_photo = file_path.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
            preparation_status = ""
            preparation_seconds = 0
            dimensions = {}
            cover = None
            if not is_photo:
                failure = "❌ Videoni yuborish uchun tayyorlab bo‘lmadi."
                source_path = file_path
                preparation = asyncio.create_task(prepare_with_timing(source_path))
                try:
                    if progress:
                        done, _ = await asyncio.wait({preparation}, timeout=1)
                        if not done:
                            await update_progress(
                                progress, f"{download_status}\n⚙️ Video Telegram uchun tayyorlanmoqda…",
                            )
                    (file_path, dimensions, streaming), prepared_at = await asyncio.shield(preparation)
                except asyncio.CancelledError:
                    (file_path, _, _), _ = await preparation
                    raise
                finally:
                    if file_path != source_path:
                        cleanup.callback(remove_download, file_path)

                if os.path.getsize(file_path) > TELEGRAM_UPLOAD_LIMIT:
                    await report_download_error(
                        message, progress, "❌ Fayl hajmi Telegram cheklovidan (50 MB) oshib ketdi."
                    )
                    return

                if dimensions:
                    cover = await asyncio.to_thread(video_cover, file_path, **dimensions)
                    prepared_at = monotonic()
                preparation_seconds = prepared_at - downloaded_at
                if not dimensions:
                    preparation_status = f"📎 Asl fayl yuboriladi ({preparation_seconds:.1f} soniya)\n"
                elif file_path == source_path:
                    preparation_status = f"🎬 Asl video yuboriladi ({preparation_seconds:.1f} soniya)\n"
                else:
                    preparation_status = f"⚙️ Video tayyorlandi ({preparation_seconds:.1f} soniya)\n"

            is_document = not is_photo and not dimensions
            upload_kind = "photo" if is_photo else "video"
            if is_document:
                upload_kind = "document"
            upload_status = f"{download_status}\n{preparation_status}"
            await update_progress(progress, f"{upload_status}📤 Telegramga yuborilmoqda…")
            if progress is None and message.chat.type != "private":
                with suppress(TelegramAPIError, TimeoutError):
                    async with asyncio.timeout(1.5):
                        await message.bot.send_chat_action(chat_id=message.chat.id, action=f"upload_{upload_kind}")

            failure = "❌ Fayl yuklab olindi, ammo Telegramga yuborib bo‘lmadi."
            file = types.FSInputFile(file_path)
            upload_at = monotonic()
            if is_photo:
                sent = await message.answer_photo(photo=file, **send_options)
                photo = sent.photo[-1] if sent and sent.photo else None
                cache_value = (photo.file_id, "photo", False) if photo else None
            elif is_document:
                await message.answer_document(document=file, disable_content_type_detection=True, **send_options)
                cache_value = None
            else:
                sent = await message.answer_video(
                    video=file, supports_streaming=streaming,
                    cover=types.BufferedInputFile(cover, filename="preview.jpg") if cover else None,
                    **dimensions, **send_options,
                )
                video = sent.video if sent else None
                sent_width = getattr(video, "width", dimensions["width"])
                sent_height = getattr(video, "height", dimensions["height"])
                expected = dimensions["width"] * sent_height
                actual = dimensions["height"] * sent_width
                if not sent_width or not sent_height or abs(actual - expected) > expected / 100:
                    logging.warning(
                        "Telegram reported %sx%s for a video sent as %sx%s.",
                        sent_width, sent_height, dimensions["width"], dimensions["height"],
                    )
                    video = None
                cache_value = (video.file_id, "video", streaming) if streaming and video else None
            upload_seconds = monotonic() - upload_at
    except Exception:
        logging.exception("Media download/preparation/upload failed: platform=%s", platform)
        await report_download_error(message, progress, failure)
        return

    logging.info(
        "Khoji media sent: %s (setup %.2fs, download %.2fs, prepare %.2fs, upload %.2fs), %s %s",
        platform, started_at - received_at, download_seconds, preparation_seconds, upload_seconds,
        upload_kind, dimensions or "",
    )
    if progress:
        with suppress(TelegramAPIError, TimeoutError):
            async with asyncio.timeout(1.5):
                await progress.delete()
    if cache_key and cache_value:
        try:
            await asyncio.to_thread(save_cached_media, *cache_key, *cache_value)
        except Exception:
            logging.warning("Khoji media cache write failed.", exc_info=True)
    await count_delivery(message, user_id)
