"""
Link orqali video, Shazam bilan aniq to'liq musiqa (Instagram/TikTok/Telegram/Shorts)
va karaoke yaratish handleri.
"""
from collections import OrderedDict
import asyncio
import html
import logging
import re
import shutil

from aiogram import Router, F
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    Message,
    CallbackQuery,
    FSInputFile,
    URLInputFile,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)

from config import Config
from database import Database
from services import MusicAPIService, AudioDownloader, AudioDownloadError
from services.link_downloader import (
    extract_urls,
    is_supported_url,
    download_media_parts,
    extract_url_metadata,
    _extract_mp3_with_ffmpeg,
    MediaDownloadError,
)
from services.karaoke import make_karaoke, KaraokeError, KARAOKE_AVAILABLE
from services.recognizer import recognize_song_from_file

logger = logging.getLogger(__name__)
router = Router()

# ----- URL va meta kesh (qisqa ID, 500 ta oxirgi havola) -----
_MAX_URL_CACHE = 500
_url_cache: OrderedDict[str, str] = OrderedDict()
_meta_cache: OrderedDict[str, dict] = OrderedDict()
_id_counter = 0
_bot_username_cache: str | None = None


async def _get_bot_username(message: Message) -> str | None:
    global _bot_username_cache
    if _bot_username_cache is None:
        try:
            _bot_username_cache = (await message.bot.me()).username
        except Exception:
            pass
    return _bot_username_cache


def _cache_url(url: str) -> str:
    """URL ni keshga saqlab qisqa ID qaytaradi."""
    global _id_counter
    for key, val in _url_cache.items():
        if val == url:
            _url_cache.move_to_end(key)
            return key
    _id_counter += 1
    uid = f"u{_id_counter}"
    _url_cache[uid] = url
    while len(_url_cache) > _MAX_URL_CACHE:
        _url_cache.popitem(last=False)
    return uid


def _get_url(uid: str) -> str | None:
    return _url_cache.get(uid)


def _fmt_duration(secs: int | None) -> str:
    if not secs:
        return "—"
    m, s = divmod(int(secs), 60)
    return f"{m}:{s:02d}"


def _detect_platform(url: str) -> str:
    """URL dan platforma nomini aniqlaydi."""
    url_l = url.lower()
    if "youtube.com" in url_l or "youtu.be" in url_l:
        return "YouTube"
    if "instagram.com" in url_l or "instagr.am" in url_l:
        return "Instagram"
    if "tiktok.com" in url_l:
        return "TikTok"
    if "twitter.com" in url_l or "x.com" in url_l:
        return "Twitter / X"
    if "facebook.com" in url_l or "fb.com" in url_l or "fb.watch" in url_l:
        return "Facebook"
    if "t.me" in url_l or "telegram.me" in url_l:
        return "Telegram"
    if "soundcloud.com" in url_l:
        return "SoundCloud"
    if "vk.com" in url_l:
        return "VKontakte"
    return "Media"


def _is_auto_reel_platform(url: str) -> bool:
    """Instagram, TikTok, Telegram va YouTube Shorts uchun avtomatik video + Shazam oqimi."""
    u = url.lower()
    return any(
        d in u
        for d in (
            "instagram.com",
            "instagr.am",
            "tiktok.com",
            "t.me/",
            "telegram.me/",
            "youtube.com/shorts/",
        )
    )


# ----- Inline klaviaturalar -----

def link_action_keyboard(url: str) -> InlineKeyboardMarkup:
    """YouTube va boshqa uzun havolalar uchun zamonaviy amal tugmalari."""
    uid = _cache_url(url)
    rows = [
        [
            InlineKeyboardButton(
                text="🎵 Musiqasini olish (MP3)",
                callback_data=f"lnk_audio:{uid}",
            ),
        ],
        [
            InlineKeyboardButton(
                text="🎧 To'liq qo'shiqni topish (Shazam)",
                callback_data=f"lnk_full:{uid}",
            ),
        ],
        [
            InlineKeyboardButton(
                text="🎬 Videosini ko'rish (10 000 MB gacha)",
                callback_data=f"lnk_video:{uid}",
            ),
        ],
        [
            InlineKeyboardButton(
                text="⚡ Video + Musiqa (ikkalasi)",
                callback_data=f"lnk_both:{uid}",
            ),
        ],
    ]
    if KARAOKE_AVAILABLE:
        rows.append([
            InlineKeyboardButton(
                text="🎤 Karaoke (instrumental)",
                callback_data=f"lnk_karaoke:{uid}",
            ),
        ])
    rows.append([
        InlineKeyboardButton(text="❌ Bekor qilish", callback_data="main_menu"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _after_audio_keyboard(uid: str, show_full_btn: bool = True) -> InlineKeyboardMarkup:
    rows = []
    if show_full_btn:
        rows.append([
            InlineKeyboardButton(
                text="🎧 To'liq versiyasini topish (Shazam)",
                callback_data=f"lnk_full:{uid}",
            )
        ])
    rows.append([
        InlineKeyboardButton(text="🎬 Videosini ko'rish", callback_data=f"lnk_video:{uid}")
    ])
    if KARAOKE_AVAILABLE:
        rows.append([
            InlineKeyboardButton(text="🎤 Karaoke yasash", callback_data=f"lnk_karaoke:{uid}")
        ])
    rows.append([InlineKeyboardButton(text="🏠 Bosh menyu", callback_data="main_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _after_video_keyboard(uid: str) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="🎵 Klip audiosi (MP3)", callback_data=f"lnk_audio:{uid}")],
        [InlineKeyboardButton(text="🎧 To'liq qo'shiqni topish (Shazam)", callback_data=f"lnk_full:{uid}")],
    ]
    if KARAOKE_AVAILABLE:
        rows.append([
            InlineKeyboardButton(text="🎤 Karaoke (minus)", callback_data=f"lnk_karaoke:{uid}")
        ])
    rows.append([InlineKeyboardButton(text="🏠 Bosh menyu", callback_data="main_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ----- Link aniqlovchi handler -----

def _has_supported_url(text: str | None) -> bool:
    """Matn ichida qo'llab-quvvatlanadigan media havola borligini tekshiradi."""
    if not text:
        return False
    return any(is_supported_url(u) for u in extract_urls(text))


@router.message(F.text.func(_has_supported_url))
async def handle_link_message(
    message: Message,
    state: FSMContext,
    db: Database,
    music_api: MusicAPIService,
    downloader: AudioDownloader,
    config: Config,
) -> None:
    """
    Instagram / TikTok / Telegram / YouTube Shorts havolalarida:
      1) Darhol videoni (500 MB gacha) yuklab yuboradi
      2) Shazam orqali videodagi haqiqiy qo'shiqni taniydi
      3) 1..5 ro'yxat + to'liq MP3 musiqani avtomatik yuboradi!
    Oddiy uzun YouTube/SoundCloud havolalarida tanlov menyusini ko'rsatadi.
    """
    urls = extract_urls(message.text or "")
    supported = [u for u in urls if is_supported_url(u)]
    if not supported:
        return

    url = supported[0]
    platform = _detect_platform(url)

    if not _is_auto_reel_platform(url):
        short_url = url[:58] + ("..." if len(url) > 58 else "")
        await message.answer(
            f"🔗 <b>{html.escape(platform)} havolasi aniqlandi!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"<code>{html.escape(short_url)}</code>\n\n"
            "👇 <i>Musiqasini eshitish yoki videosini ko'rish uchun tanlang (10 000 MB gacha):</i>",
            reply_markup=link_action_keyboard(url),
            disable_web_page_preview=True,
        )
        return

    # Instagram / TikTok / Telegram / Shorts -> @Instagrambot uslubida avtomatik video + Shazam + to'liq musiqa!
    uid = _cache_url(url)
    lang = await db.get_user_language(message.from_user.id) or "uz"
    status = await message.answer(
        f"⏳ <b>{html.escape(platform)} videosi va musiqasi tayyorlanmoqda...</b>"
    )

    bot_username = await _get_bot_username(message)
    bot_tag = f"@{bot_username}" if bot_username else "V.Muzik"

    temp_dir: str | None = None
    try:
        await message.bot.send_chat_action(message.chat.id, ChatAction.UPLOAD_VIDEO)
        parts, meta, temp_dir = await download_media_parts(url, mode="video")
        _meta_cache[uid] = meta

        async def _send_videos() -> None:
            total = len(parts)
            for idx, file_path in enumerate(parts, start=1):
                part_info = f"\n📦 <b>Qism {idx}/{total}</b>" if total > 1 else ""
                v_caption = f"❤️ {html.escape(bot_tag)} orqali yuklab olindi 🚀{part_info}"
                for attempt in range(2):
                    try:
                        await message.answer_video(
                            video=FSInputFile(file_path),
                            caption=v_caption,
                            supports_streaming=True,
                            request_timeout=300,
                        )
                        break
                    except TelegramRetryAfter as e:
                        await asyncio.sleep(e.retry_after + 1)
                    except TelegramNetworkError:
                        if attempt == 0:
                            await asyncio.sleep(2)
                            continue
                        raise

        # Video yuklash va Shazam aniqlashni BIR VAQTDA (parallel) bajaramiz — 2-3x tezroq!
        _, recognized = await asyncio.gather(
            _send_videos(),
            recognize_song_from_file(parts[0]),
        )

        if recognized:
            query = f"{recognized.artist} - {recognized.title}"
            from handlers.search import _run_search

            found = await _run_search(
                message=message,
                query=query,
                lang=lang,
                db=db,
                music_api=music_api,
                config=config,
                downloader=downloader,
                auto_send_first=True,
                video_uid=uid,
                status_msg=status,
            )
            if found:
                return

        # 3. Shazam topmasa: agar Instagram rasmiy music_track metasi bo'lsa — o'shandan qidiramiz
        meta_query = _build_song_query_from_meta(meta, allow_caption=False)
        if meta_query:
            from handlers.search import _run_search

            found = await _run_search(
                message=message,
                query=meta_query,
                lang=lang,
                db=db,
                music_api=music_api,
                config=config,
                downloader=downloader,
                auto_send_first=True,
                video_uid=uid,
                status_msg=status,
            )
            if found:
                return

        # 4. Aks holda klipning o'zidan toza MP3 ajratib yuboramiz (boshqa noto'g'ri qo'shiq bermaslik uchun!)
        mp3_file = _extract_mp3_with_ffmpeg(parts[0], parts[0].parent)
        dur = meta.get("duration")
        await message.answer_audio(
            audio=FSInputFile(mp3_file),
            title=meta.get("title") or f"{platform} Audio",
            performer=meta.get("uploader") or bot_tag,
            duration=int(dur) if dur else None,
            caption=(
                f"🎵 <b>Videodan ajratilgan audio</b>\n"
                f"⏱ {_fmt_duration(dur)}\n\n"
                f"❤️ {html.escape(bot_tag)} orqali tez va oson! 🚀"
            ),
            reply_markup=_after_audio_keyboard(uid, show_full_btn=True),
            request_timeout=300,
        )
        try:
            await status.delete()
        except TelegramBadRequest:
            pass

    except MediaDownloadError as e:
        logger.warning("Avto havola yuklash xatosi (%s): %s", url, e)
        # Agar video yuklanmasa ham, Telegram/Instagram audio post bo'lishi mumkin — audio sifatida sinab ko'ramiz
        try:
            await _send_audio_from_url(message, url, uid)
            try:
                await status.delete()
            except TelegramBadRequest:
                pass
            return
        except Exception:
            pass
        try:
            await status.edit_text(
                "❌ <b>Havoladan yuklab bo'lmadi.</b>\n\n"
                "<i>Sabab: profil/kanal yopiq, post o'chirilgan yoki havola eskirgan.</i>",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🏠 Bosh menyu", callback_data="main_menu")]
                ]),
            )
        except TelegramBadRequest:
            pass
    finally:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)


# ----- Yordamchi yuborish funksiyalari -----

async def _send_audio_from_url(target_msg: Message, url: str, uid: str) -> None:
    temp_dir: str | None = None
    try:
        await target_msg.bot.send_chat_action(target_msg.chat.id, ChatAction.UPLOAD_VOICE)
        parts, meta, temp_dir = await download_media_parts(url, mode="audio")
        _meta_cache[uid] = meta

        title = meta["title"]
        artist = meta["uploader"] or "V.Muzik"
        dur = meta.get("duration")
        thumb = URLInputFile(meta["thumbnail"]) if meta.get("thumbnail") else None
        total = len(parts)
        is_short_clip = dur is None or dur < 120 or bool(meta.get("music_track"))

        for idx, file_path in enumerate(parts, start=1):
            part_tag = f" ({idx}/{total})" if total > 1 else ""
            caption = (
                f"🎵 <b>{html.escape(title)}</b>{part_tag}\n"
                f"👤 {html.escape(artist)}  •  ⏱ {_fmt_duration(dur)}"
            )
            kb = _after_audio_keyboard(uid, show_full_btn=is_short_clip) if idx == total else None
            while True:
                try:
                    await target_msg.answer_audio(
                        audio=FSInputFile(file_path),
                        caption=caption,
                        title=f"{title}{part_tag}",
                        performer=artist,
                        duration=dur if total == 1 else None,
                        thumbnail=thumb,
                        reply_markup=kb,
                        request_timeout=300,
                    )
                    break
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after + 1)
                except TelegramBadRequest:
                    await target_msg.answer_audio(
                        audio=FSInputFile(file_path),
                        caption=caption,
                        title=f"{title}{part_tag}",
                        performer=artist,
                        duration=dur if total == 1 else None,
                        reply_markup=kb,
                        request_timeout=300,
                    )
                    break
    finally:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)


async def _send_video_from_url(target_msg: Message, url: str, uid: str) -> None:
    temp_dir: str | None = None
    try:
        await target_msg.bot.send_chat_action(target_msg.chat.id, ChatAction.UPLOAD_VIDEO)
        parts, meta, temp_dir = await download_media_parts(url, mode="video")
        _meta_cache[uid] = meta

        title = meta["title"]
        artist = meta["uploader"] or "—"
        dur = meta.get("duration")
        size_mb = meta.get("total_size_mb")
        total = len(parts)

        for idx, file_path in enumerate(parts, start=1):
            part_info = f"\n📦 <b>Qism {idx}/{total}</b>" if total > 1 else ""
            size_info = f"  •  💾 {size_mb} MB" if size_mb else ""
            caption = (
                f"🎬 <b>{html.escape(title)}</b>\n"
                f"👤 {html.escape(artist)}  •  ⏱ {_fmt_duration(dur)}{size_info}{part_info}"
            )
            kb = _after_video_keyboard(uid) if idx == total else None
            while True:
                try:
                    await target_msg.answer_video(
                        video=FSInputFile(file_path),
                        caption=caption,
                        reply_markup=kb,
                        supports_streaming=True,
                        request_timeout=300,
                    )
                    break
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after + 1)
    finally:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)


# ----- AUDIO yuklab olish -----

@router.callback_query(F.data.startswith("lnk_audio:"))
async def cb_download_audio(callback: CallbackQuery) -> None:
    """Havoladan musiqani (MP3) ajratib Telegram ga yuboradi."""
    uid = callback.data.split(":", 1)[1]
    url = _get_url(uid)
    if not url:
        await callback.answer("❌ Havola eskirgan, qayta yuboring.", show_alert=True)
        return

    status = await callback.message.answer(
        "⏳ <b>Musiqa ajratilmoqda...</b>\n"
        "🎵 Yuqori sifatli MP3 tayyorlanmoqda, biroz kuting..."
    )
    await callback.answer("🎵")

    try:
        await _send_audio_from_url(callback.message, url, uid)
        try:
            await status.delete()
        except TelegramBadRequest:
            pass
    except MediaDownloadError as e:
        logger.warning("Audio yuklab olishda xato: %s", e)
        await status.edit_text(
            "❌ <b>Musiqani yuklab bo'lmadi.</b>\n\n"
            "<i>Sabab: profil/kanal yopiq, havola eskirgan yoki fayl 10 000 MB dan katta.</i>\n"
            "Boshqa ochiq havola yuborib ko'ring.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🏠 Bosh menyu", callback_data="main_menu")]
            ]),
        )
    except Exception as e:
        logger.exception("Audio yuborishda kutilmagan xato: %s", e)
        await status.edit_text("❌ Audio yuborishda xatolik yuz berdi. Qayta urinib ko'ring.")


# ----- TO'LIQ QO'SHIQNI TOPISH (Shazam + Meta) -----

def _build_song_query_from_meta(meta: dict, allow_caption: bool = True) -> str:
    """Instagram/TikTok metama'lumotidan to'liq qo'shiq qidiruv so'rovini tuzadi."""
    track = (meta.get("music_track") or "").strip()
    artist = (meta.get("music_artist") or "").strip()
    if track.lower().startswith(("original audio", "оригинальный звук", "original sound")):
        track = ""
    if track and artist:
        return f"{artist} - {track}"
    if track:
        return track

    if not allow_caption:
        return ""

    raw = (meta.get("description") or meta.get("title") or "").strip()
    cleaned = re.sub(r"https?://\S+|[@#]\S+", " ", raw)
    cleaned = re.sub(r"Video by .*$", "", cleaned, flags=re.I)
    first_line = next((ln.strip() for ln in cleaned.splitlines() if len(ln.strip()) >= 3), "")
    first_line = re.sub(r"\s{2,}", " ", first_line).strip(" -–—|.,:")
    if len(first_line) > 70:
        first_line = first_line[:70].rsplit(" ", 1)[0]
    if first_line.lower().startswith(("reel by ", "video by ", "post by ")):
        return ""
    return first_line


@router.callback_query(F.data.startswith("lnk_full:"))
async def cb_find_full_track(
    callback: CallbackQuery,
    db: Database,
    music_api: MusicAPIService,
    downloader: AudioDownloader,
    config: Config,
) -> None:
    """Klipdagi qo'shiqni Shazam orqali aniqlab TO'LIQ (3–6 daqiqalik) versiyasini yuboradi."""
    uid = callback.data.split(":", 1)[1]
    url = _get_url(uid)
    if not url:
        await callback.answer("❌ Havola eskirgan, qayta yuboring.", show_alert=True)
        return

    status = await callback.message.answer(
        "🎧 <b>Shazam orqali to'liq qo'shiq aniqlanmoqda...</b>\n"
        "⏳ <i>Biroz kuting...</i>"
    )
    await callback.answer("🎧")

    lang = await db.get_user_language(callback.from_user.id) or "uz"
    query = ""
    temp_dir: str | None = None
    try:
        parts, meta, temp_dir = await download_media_parts(url, mode="audio")
        _meta_cache[uid] = meta
        rec = await recognize_song_from_file(parts[0])
        if rec:
            query = f"{rec.artist} - {rec.title}"
        else:
            query = _build_song_query_from_meta(meta, allow_caption=False)
    except Exception as exc:
        logger.debug("lnk_full download/shazam failed: %s", exc)
        meta = _meta_cache.get(uid) or await extract_url_metadata(url)
        query = _build_song_query_from_meta(meta or {}, allow_caption=False)
    finally:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)

    if not query:
        await status.edit_text(
            "🎵 <b>Bu videodagi audio Shazam bazasida topilmadi.</b>\n\n"
            "✍️ Qo'shiqchi yoki qo'shiq nomini yozib (yoki golosda aytib) yuboring — "
            "darhol <b>to'liq versiyasini</b> tashlab beraman!",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🏠 Bosh menyu", callback_data="main_menu")]
            ]),
        )
        return

    from handlers.search import _run_search

    await _run_search(
        message=callback.message,
        query=query,
        lang=lang,
        db=db,
        music_api=music_api,
        config=config,
        downloader=downloader,
        auto_send_first=True,
        video_uid=uid,
        status_msg=status,
    )


# ----- VIDEO yuklab olish (500 MB gacha) -----

@router.callback_query(F.data.startswith("lnk_video:"))
async def cb_download_video(callback: CallbackQuery) -> None:
    """Havoladan videoni (500 MB gacha) yuklab Telegram ga yuboradi."""
    uid = callback.data.split(":", 1)[1]
    url = _get_url(uid)
    if not url:
        await callback.answer("❌ Havola eskirgan, qayta yuboring.", show_alert=True)
        return

    status = await callback.message.answer(
        "⏳ <b>Video yuklanmoqda...</b>\n"
        "🎬 <i>10 000 MB gacha videolar ham qabul qilinadi — hajmiga qarab biroz kuting!</i>"
    )
    await callback.answer("🎬")

    try:
        await _send_video_from_url(callback.message, url, uid)
        try:
            await status.delete()
        except TelegramBadRequest:
            pass
    except MediaDownloadError as e:
        logger.warning("Video yuklab olishda xato: %s", e)
        await status.edit_text(
            "❌ <b>Videoni yuklab bo'lmadi.</b>\n\n"
            "<i>Sabab: post yopiq/o'chirilgan yoki havola 10 000 MB dan oshadi.</i>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🎵 Musiqasini sinab ko'rish", callback_data=f"lnk_audio:{uid}")],
                [InlineKeyboardButton(text="🏠 Bosh menyu", callback_data="main_menu")],
            ]),
        )
    except Exception as e:
        logger.exception("Video yuborishda kutilmagan xato: %s", e)
        await status.edit_text("❌ Video yuborishda xatolik yuz berdi. Qayta urinib ko'ring.")


# ----- VIDEO + MUSIQA (ikkalasi) -----

@router.callback_query(F.data.startswith("lnk_both:"))
async def cb_download_both(callback: CallbackQuery) -> None:
    """Havoladan ham videosini, ham musiqasini ketma-ket yuboradi."""
    uid = callback.data.split(":", 1)[1]
    url = _get_url(uid)
    if not url:
        await callback.answer("❌ Havola eskirgan, qayta yuboring.", show_alert=True)
        return

    status = await callback.message.answer(
        "⚡ <b>Video va Musiqa tayyorlanmoqda...</b>\n"
        "1️⃣ Video yuklanmoqda (10 000 MB gacha)...\n"
        "2️⃣ So'ng MP3 musiqasi yuboriladi..."
    )
    await callback.answer("⚡")

    try:
        await _send_video_from_url(callback.message, url, uid)
        try:
            await status.edit_text(
                "⚡ <b>Video yuborildi!</b>\n2️⃣ Endi musiqasi (MP3) tayyorlanmoqda..."
            )
        except TelegramBadRequest:
            pass
        await _send_audio_from_url(callback.message, url, uid)
        try:
            await status.delete()
        except TelegramBadRequest:
            pass
    except MediaDownloadError as e:
        logger.warning("Both yuklab olishda xato: %s", e)
        await status.edit_text(
            "❌ <b>Media yuklab bo'lmadi.</b>\n"
            "<i>Profil/kanal yopiq bo'lishi yoki havola eskirgan bo'lishi mumkin.</i>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🏠 Bosh menyu", callback_data="main_menu")]
            ]),
        )
    except Exception as e:
        logger.exception("Both yuborishda kutilmagan xato: %s", e)
        await status.edit_text("❌ Media yuborishda xatolik yuz berdi.")


# ----- KARAOKE -----

@router.callback_query(F.data.startswith("lnk_karaoke:"))
async def cb_make_karaoke(callback: CallbackQuery) -> None:
    """Linkdan audio yuklab karaoke (instrumental) trek yaratadi."""
    uid = callback.data.split(":", 1)[1]
    url = _get_url(uid)
    if not url:
        await callback.answer("❌ Havola eskirgan, qayta yuboring.", show_alert=True)
        return

    if not KARAOKE_AVAILABLE:
        await callback.answer(
            "⚠️ Karaoke funksiyasi hozircha mavjud emas.",
            show_alert=True,
        )
        return

    status = await callback.message.answer(
        "🎤 <b>Karaoke tayyorlanmoqda...</b>\n\n"
        "1️⃣ Audio yuklanmoqda...\n"
        "2️⃣ Vokal olib tashlanmoqda (biroz kuting)...",
    )
    await callback.answer("🎤")

    audio_tmp: str | None = None
    karaoke_tmp: str | None = None
    try:
        await callback.message.bot.send_chat_action(callback.message.chat.id, ChatAction.UPLOAD_VOICE)
        parts, meta, audio_tmp = await download_media_parts(url, mode="audio")
        file_path = parts[0]

        try:
            await status.edit_text(
                "🎤 <b>Karaoke tayyorlanmoqda...</b>\n\n"
                "✅ Audio yuklandi!\n"
                "🎹 Instrumental ajratilmoqda...",
            )
        except TelegramBadRequest:
            pass

        instrumental, vocals, karaoke_tmp = await make_karaoke(file_path)

        title = meta["title"]
        artist = meta["uploader"] or "V.Muzik"
        dur = meta.get("duration")

        await callback.message.answer_audio(
            audio=FSInputFile(instrumental),
            caption=(
                f"🎹 <b>Karaoke (Instrumental)</b>\n"
                f"🎵 {html.escape(title)}\n"
                f"👤 {html.escape(artist)}\n\n"
                f"<i>Vokal pasaytirildi — bemalol kuylashingiz mumkin!</i>"
            ),
            title=f"{title} (Karaoke)",
            performer=artist,
            duration=int(dur) if dur else None,
            reply_markup=_after_audio_keyboard(uid, show_full_btn=False) if vocals is None else None,
            request_timeout=300,
        )

        if vocals is not None:
            await callback.message.answer_audio(
                audio=FSInputFile(vocals),
                caption=(
                    f"🎤 <b>Vokal (a cappella)</b>\n"
                    f"🎵 {html.escape(title)}\n"
                    f"👤 {html.escape(artist)}"
                ),
                title=f"{title} (Vocals)",
                performer=artist,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🏠 Bosh menyu", callback_data="main_menu")]
                ]),
                request_timeout=300,
            )
        try:
            await status.delete()
        except TelegramBadRequest:
            pass

    except MediaDownloadError as e:
        logger.warning("Karaoke uchun audio yuklab olishda xato: %s", e)
        await status.edit_text(
            "❌ Audio yuklab bo'lmadi. Havolani tekshiring.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🏠 Bosh menyu", callback_data="main_menu")]
            ]),
        )
    except KaraokeError as e:
        logger.warning("Karaoke xatosi: %s", e)
        await status.edit_text(
            f"❌ <b>Karaoke yaratib bo'lmadi.</b>\n\n<i>{html.escape(str(e)[:200])}</i>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🏠 Bosh menyu", callback_data="main_menu")]
            ]),
        )
    finally:
        if audio_tmp:
            shutil.rmtree(audio_tmp, ignore_errors=True)
        if karaoke_tmp:
            shutil.rmtree(karaoke_tmp, ignore_errors=True)
