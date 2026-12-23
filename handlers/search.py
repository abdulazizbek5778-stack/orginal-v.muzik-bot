from collections import OrderedDict
import asyncio
import hashlib
import html
import logging
import shutil
import tempfile
from pathlib import Path

from aiogram import Router, F
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, FSInputFile, URLInputFile

from config import Config
from database import Database
from keyboards import (
    language_keyboard,
    tracks_keyboard,
    audio_player_keyboard,
    favorites_keyboard,
    favorite_track_keyboard,
    main_menu_keyboard,
)
from locales import t, SUPPORTED_LANGUAGES
from services import (
    MusicAPIService,
    MusicAPIError,
    MusicConfigError,
    TrackInfo,
    AudioDownloader,
    AudioDownloadError,
)
from services.karaoke import make_karaoke, KaraokeError, KARAOKE_AVAILABLE
from services.recognizer import recognize_song_from_file, transcribe_voice_query, get_trending_chart

logger = logging.getLogger(__name__)
router = Router()

TOP_BUTTON_TEXTS = {t(lang, "menu_top") for lang in SUPPORTED_LANGUAGES}
FAV_BUTTON_TEXTS = {t(lang, "menu_favorites") for lang in SUPPORTED_LANGUAGES}

# Oxirgi 500 ta qidiruv natijasini saqlaydi (pagination va tugmalar barqaror ishlashi uchun)
_MAX_SEARCH_CACHE = 500
_search_cache: OrderedDict[str, tuple[str, list[TrackInfo], str | None]] = OrderedDict()
_bot_username_cache: str | None = None


async def _get_bot_username(bot) -> str | None:
    global _bot_username_cache
    if _bot_username_cache is None:
        try:
            _bot_username_cache = (await bot.me()).username
        except Exception:
            pass
    return _bot_username_cache


def _store_search(
    query: str, tracks: list[TrackInfo], video_uid: str | None = None
) -> str:
    """Qidiruv natijalarini qisqa ID ostida xotirada saqlaydi."""
    normalized = query.strip().lower()
    sid = hashlib.md5(normalized.encode("utf-8")).hexdigest()[:10]
    _search_cache[sid] = (query.strip(), tracks, video_uid)
    _search_cache.move_to_end(sid)
    while len(_search_cache) > _MAX_SEARCH_CACHE:
        _search_cache.popitem(last=False)
    return sid


def _get_search(sid: str) -> tuple[str, list[TrackInfo], str | None] | None:
    entry = _search_cache.get(sid)
    if entry is not None:
        _search_cache.move_to_end(sid)
    return entry


def _fmt_duration(seconds: int | None, fallback: str = "—") -> str:
    if not seconds or seconds <= 0:
        return fallback
    m, s = divmod(int(seconds), 60)
    return f"{m}:{s:02d}"


def _format_results_text(
    tracks: list[TrackInfo],
    query: str,
    start_idx: int,
    total: int,
    lang: str,
    bot_username: str | None = None,
) -> str:
    """Qo'shiqlar ro'yxatini zamonaviy, ixcham (1..5) ko'rinishda formatlaydi."""
    header = t(lang, "results_header", query=html.escape(query))
    item_lines: list[str] = []

    for idx, track in enumerate(tracks, start=start_idx):
        item_lines.append(
            t(
                lang,
                "track_item",
                idx=idx,
                title=html.escape(track.title),
                artist=html.escape(track.artist),
                duration=html.escape(track.duration_str or "—"),
                meta="",
            )
        )

    footer = ""
    if bot_username:
        footer = f"\n\n❤️ @{html.escape(bot_username)} orqali istalgan musiqangizni tez va oson toping! 🚀"
    return header + "\n" + "\n".join(item_lines) + footer


async def _find_all_tracks(
    query: str,
    db: Database,
    music_api: MusicAPIService,
) -> list[TrackInfo]:
    """API/YouTube va saqlangan kutubxonadan mos qo'shiqlarni birlashtiradi."""
    custom_rows = await db.search_custom_tracks(query, limit=5)
    custom_tracks = [
        TrackInfo(
            title=r["title"],
            artist=r["artist"],
            genre=None,
            year=None,
            album="Kutubxona",
            duration_str="—",
            description=None,
            listen_url="",
            cached_file_id=r["file_id"],
        )
        for r in custom_rows
    ]

    api_tracks = await music_api.search_tracks(query)
    if not custom_tracks:
        return api_tracks

    seen = {(tr.artist.strip().lower(), tr.title.strip().lower()) for tr in custom_tracks}
    merged = list(custom_tracks)
    for tr in api_tracks:
        key = (tr.artist.strip().lower(), tr.title.strip().lower())
        if key not in seen:
            seen.add(key)
            merged.append(tr)
    return merged


async def _run_search(
    message: Message,
    query: str,
    lang: str,
    db: Database,
    music_api: MusicAPIService,
    config: Config,
    downloader: AudioDownloader | None = None,
    auto_send_first: bool = False,
    video_uid: str | None = None,
    status_msg: Message | None = None,
) -> bool:
    """Qidiruvni bajarib, ixcham natija kartasi (va xohlasa #1 to'liq audio) yuboradi."""
    wait_msg = status_msg or await message.answer(
        t(lang, "searching", query=html.escape(query))
    )

    try:
        all_tracks = await _find_all_tracks(query, db, music_api)
    except MusicConfigError:
        await wait_msg.edit_text(t(lang, "error_config"))
        return False
    except MusicAPIError as exc:
        logger.warning("Music API xatosi: %s", exc)
        await wait_msg.edit_text(t(lang, "error_api"))
        return False
    except Exception as exc:
        logger.exception("Kutilmagan xato: %s", exc)
        await wait_msg.edit_text(t(lang, "error_unknown"))
        return False

    if not all_tracks:
        await wait_msg.edit_text(t(lang, "not_found", query=html.escape(query)))
        return False

    per_page = min(5, config.results_per_page) if video_uid else config.results_per_page
    page_tracks = all_tracks[:per_page]
    search_id = _store_search(query, all_tracks, video_uid=video_uid)

    bot_username = await _get_bot_username(message.bot)

    text = _format_results_text(
        tracks=page_tracks,
        query=query,
        start_idx=1,
        total=len(all_tracks),
        lang=lang,
        bot_username=bot_username,
    )
    kb = tracks_keyboard(
        tracks=page_tracks,
        start_idx=1,
        lang=lang,
        search_id=search_id,
        offset=0,
        per_page=per_page,
        total=len(all_tracks),
        video_uid=video_uid,
    )
    await wait_msg.edit_text(text, reply_markup=kb, disable_web_page_preview=True)

    if auto_send_first and downloader is not None:
        player_kb = audio_player_keyboard(lang, search_id, 0)
        await _send_full_track(
            target_message=message,
            track=page_tracks[0],
            lang=lang,
            db=db,
            downloader=downloader,
            player_kb=player_kb,
            show_status=False,
        )
    return True


async def _send_full_track(
    target_message: Message,
    track: TrackInfo,
    lang: str,
    db: Database,
    downloader: AudioDownloader,
    player_kb=None,
    show_status: bool = True,
) -> bool:
    """
    Bitta qo'shiqning to'liq audiosini (keshdan yoki YouTube/SoundCloud dan yuklab) yuboradi.
    """
    cache_key = downloader.cache_key(track.artist, track.title)
    cached_id = track.cached_file_id or downloader.get_cached_file_id(track.artist, track.title)
    cached_dur: int | None = track.duration_sec

    if not cached_id:
        db_cached = await db.get_cached_audio(cache_key)
        if db_cached:
            cached_id, db_dur = db_cached
            if db_dur:
                cached_dur = db_dur
            downloader.save_file_id(track.artist, track.title, cached_id)

    def build_caption(dur_seconds: int | None, is_preview: bool = False) -> str:
        dur_text = _fmt_duration(dur_seconds, track.duration_str or "—")
        cap = t(
            lang,
            "audio_caption",
            title=html.escape(track.title),
            artist=html.escape(track.artist),
            genre=html.escape(track.genre or t(lang, "unknown_genre")),
            year=html.escape(track.year or t(lang, "unknown_year")),
            duration=html.escape(dur_text),
        )
        if is_preview:
            cap += t(lang, "audio_preview_note")
        return cap

    if cached_id:
        try:
            await target_message.answer_audio(
                audio=cached_id,
                title=track.title,
                performer=track.artist,
                duration=cached_dur,
                caption=build_caption(cached_dur),
                reply_markup=player_kb,
            )
            return True
        except TelegramBadRequest:
            pass

    status_msg: Message | None = None
    if show_status:
        status_msg = await target_message.answer(
            t(
                lang,
                "loading_audio",
                artist=html.escape(track.artist),
                title=html.escape(track.title),
            )
        )

    temp_dir: str | None = None
    try:
        await target_message.bot.send_chat_action(
            chat_id=target_message.chat.id,
            action=ChatAction.UPLOAD_VOICE,
        )
        file_paths, temp_dir, dl_meta = await downloader.download_parts(
            track.artist,
            track.title,
            source_url=track.source_url,
        )

        dur_s = dl_meta.get("duration") or track.duration_sec
        dur_int = int(dur_s) if dur_s else None

        thumb = URLInputFile(track.artwork_url) if track.artwork_url else None
        total_parts = len(file_paths)
        first_sent = None
        for idx, file_path in enumerate(file_paths, start=1):
            part_note = f"\n📦 <i>Qism {idx}/{total_parts}</i>" if total_parts > 1 else ""
            cap = build_caption(dur_int) + part_note
            kb = player_kb if idx == total_parts else None
            for attempt in range(2):
                try:
                    sent = await target_message.answer_audio(
                        audio=FSInputFile(file_path),
                        title=track.title if total_parts == 1 else f"{track.title} ({idx}/{total_parts})",
                        performer=track.artist,
                        duration=dur_int if total_parts == 1 else None,
                        thumbnail=thumb,
                        caption=cap,
                        reply_markup=kb,
                        request_timeout=300,
                    )
                    break
                except TelegramRetryAfter as exc:
                    await asyncio.sleep(exc.retry_after + 1)
                except TelegramNetworkError:
                    if attempt == 0:
                        await asyncio.sleep(2)
                        continue
                    raise
                except TelegramBadRequest:
                    sent = await target_message.answer_audio(
                        audio=FSInputFile(file_path),
                        title=track.title if total_parts == 1 else f"{track.title} ({idx}/{total_parts})",
                        performer=track.artist,
                        duration=dur_int if total_parts == 1 else None,
                        caption=cap,
                        reply_markup=kb,
                        request_timeout=300,
                    )
                    break
            if first_sent is None:
                first_sent = sent

        if total_parts == 1 and first_sent and first_sent.audio:
            downloader.save_file_id(track.artist, track.title, first_sent.audio.file_id)
            await db.save_cached_audio(cache_key, first_sent.audio.file_id, dur_int)

        if status_msg:
            try:
                await status_msg.delete()
            except TelegramBadRequest:
                pass
        return True

    except AudioDownloadError:
        if track.preview_url:
            try:
                await target_message.answer_audio(
                    audio=URLInputFile(track.preview_url, filename=f"{track.title}.m4a"),
                    title=track.title,
                    performer=track.artist,
                    duration=30,
                    caption=build_caption(30, is_preview=True),
                    reply_markup=player_kb,
                )
                if status_msg:
                    try:
                        await status_msg.delete()
                    except TelegramBadRequest:
                        pass
                return True
            except Exception:
                pass
        if status_msg:
            try:
                await status_msg.edit_text(
                    t(
                        lang,
                        "audio_error",
                        artist=html.escape(track.artist),
                        title=html.escape(track.title),
                    )
                )
            except TelegramBadRequest:
                pass
        return False
    except Exception as exc:
        logger.exception("Audio yuborishda xato: %s", exc)
        if status_msg:
            try:
                await status_msg.edit_text(
                    t(
                        lang,
                        "audio_error",
                        artist=html.escape(track.artist),
                        title=html.escape(track.title),
                    )
                )
            except TelegramBadRequest:
                pass
        return False
    finally:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)


@router.message(Command("top"))
@router.message(F.text.in_(TOP_BUTTON_TEXTS))
async def handle_top_hits(
    message: Message,
    db: Database,
    music_api: MusicAPIService,
    config: Config,
) -> None:
    """🔥 Top xitlar: bugungi eng mashhur qo'shiqlarni ko'rsatadi."""
    lang = await db.get_user_language(message.from_user.id) or "uz"
    wait_msg = await message.answer(t(lang, "top_loading"))

    cached_top = music_api.cache.get("__top_hits__")
    if cached_top is None:
        pairs = await get_trending_chart(limit=15)
        if pairs:
            cached_top = [
                TrackInfo(
                    title=title,
                    artist=artist,
                    genre="Top Chart",
                    year=None,
                    album="Top Hits",
                    duration_str="—",
                    description=None,
                    listen_url="",
                )
                for artist, title in pairs
            ]
        else:
            # Zaxira: mashhur xitlar qidiruvi
            cached_top = await music_api.search_tracks("Yulduz Usmonova")
        if cached_top:
            music_api.cache.set("__top_hits__", cached_top)

    if not cached_top:
        await wait_msg.edit_text(t(lang, "error_api"))
        return

    per_page = min(5, config.results_per_page)
    page_tracks = cached_top[:per_page]
    top_title = t(lang, "top_title")
    search_id = _store_search(top_title, cached_top)
    bot_username = await _get_bot_username(message.bot)

    text = _format_results_text(
        tracks=page_tracks,
        query=top_title,
        start_idx=1,
        total=len(cached_top),
        lang=lang,
        bot_username=bot_username,
    )
    kb = tracks_keyboard(
        tracks=page_tracks,
        start_idx=1,
        lang=lang,
        search_id=search_id,
        offset=0,
        per_page=per_page,
        total=len(cached_top),
    )
    await wait_msg.edit_text(text, reply_markup=kb, disable_web_page_preview=True)


@router.message(Command("favorites"))
@router.message(F.text.in_(FAV_BUTTON_TEXTS))
async def handle_favorites_list(message: Message, db: Database) -> None:
    """❤️ Sevimlilar: foydalanuvchi saqlagan qo'shiqlarni ko'rsatadi."""
    lang = await db.get_user_language(message.from_user.id) or "uz"
    tracks, total = await db.get_favorites(message.from_user.id, limit=8, offset=0)
    if not tracks:
        await message.answer(t(lang, "fav_empty"), reply_markup=main_menu_keyboard(lang))
        return
    await message.answer(
        t(lang, "fav_header", total=total),
        reply_markup=favorites_keyboard(tracks, lang, offset=0, total=total),
    )


@router.callback_query(F.data.startswith("fav:"))
async def handle_save_favorite(callback: CallbackQuery, db: Database) -> None:
    """Tinglanayotgan audio ostidagi '❤️ Saqlash' tugmasi."""
    lang = await db.get_user_language(callback.from_user.id) or "uz"
    audio = callback.message.audio if callback.message else None
    if not audio:
        await callback.answer(t(lang, "error_unknown"), show_alert=True)
        return

    title = audio.title or "Unknown"
    artist = audio.performer or "Unknown"
    try:
        _, search_id, idx_str = callback.data.split(":", 2)
        cached = _get_search(search_id)
        if cached:
            idx = int(idx_str)
            if 0 <= idx < len(cached[1]):
                title = cached[1][idx].title
                artist = cached[1][idx].artist
    except Exception:
        pass

    await db.add_favorite(
        user_id=callback.from_user.id,
        title=title,
        artist=artist,
        file_id=audio.file_id,
        duration=audio.duration,
    )
    await callback.answer(t(lang, "fav_saved"), show_alert=False)


@router.callback_query(F.data.startswith("fav_more:"))
async def handle_favorites_more(callback: CallbackQuery, db: Database) -> None:
    lang = await db.get_user_language(callback.from_user.id) or "uz"
    try:
        offset = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer(t(lang, "error_unknown"), show_alert=True)
        return
    tracks, total = await db.get_favorites(callback.from_user.id, limit=8, offset=offset)
    if not tracks:
        await callback.answer(t(lang, "no_more_results"), show_alert=True)
        return
    await callback.message.edit_reply_markup(
        reply_markup=favorites_keyboard(tracks, lang, offset=offset, total=total)
    )
    await callback.answer()


@router.callback_query(F.data.startswith("fav_play:"))
async def handle_favorite_play(callback: CallbackQuery, db: Database) -> None:
    lang = await db.get_user_language(callback.from_user.id) or "uz"
    try:
        fav_id = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer(t(lang, "error_unknown"), show_alert=True)
        return
    tr = await db.get_favorite(callback.from_user.id, fav_id)
    if not tr:
        await callback.answer(t(lang, "no_more_results"), show_alert=True)
        return
    await callback.message.answer_audio(
        audio=tr["file_id"],
        title=tr["title"],
        performer=tr["artist"],
        duration=tr.get("duration"),
        caption=f"❤️ <b>{html.escape(tr['title'])}</b>\n👤 {html.escape(tr['artist'])}",
        reply_markup=favorite_track_keyboard(fav_id, lang),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("fav_del:"))
async def handle_favorite_delete(callback: CallbackQuery, db: Database) -> None:
    lang = await db.get_user_language(callback.from_user.id) or "uz"
    try:
        fav_id = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer(t(lang, "error_unknown"), show_alert=True)
        return
    deleted = await db.delete_favorite(callback.from_user.id, fav_id)
    if deleted:
        try:
            await callback.message.delete()
        except TelegramBadRequest:
            pass
        await callback.answer(t(lang, "fav_deleted"), show_alert=True)
    else:
        await callback.answer(t(lang, "error_unknown"), show_alert=True)


@router.message(F.text & ~F.text.startswith("/"))
async def handle_music_search(
    message: Message,
    db: Database,
    music_api: MusicAPIService,
    config: Config,
) -> None:
    """Foydalanuvchi yuborgan qo'shiqchi yoki qo'shiq nomi bo'yicha qidiradi."""
    lang = await db.get_user_language(message.from_user.id) or "uz"

    query = (message.text or "").strip()
    if not query:
        await message.answer(t(lang, "empty_query"))
        return

    await _run_search(message, query, lang, db, music_api, config)


async def _handle_voice_or_videonote(
    message: Message,
    file_id: str,
    ext: str,
    db: Database,
    music_api: MusicAPIService,
    downloader: AudioDownloader,
    config: Config,
) -> None:
    """Golos (voice) yoki dumaloq videodan Shazam + nutq orqali musiqani topadi."""
    lang = await db.get_user_language(message.from_user.id) or "uz"
    status_msg = await message.answer(
        "🎙 <b>Ovoz eshitilmoqda...</b>\n"
        "🎧 <i>Shazam va ovozli qidiruv orqali qo'shiq aniqlanmoqda...</i>"
    )

    temp_dir = tempfile.mkdtemp(prefix="vmuzik_voice_")
    try:
        tg_file = await message.bot.get_file(file_id)
        local_path = Path(temp_dir) / f"input.{ext}"
        await message.bot.download_file(tg_file.file_path, destination=local_path)

        # 1. Avval Shazam bilan musiqani taniymiz (agar mikrofon orqali qo'shiq qo'yilgan bo'lsa)
        recognized = await recognize_song_from_file(local_path)
        if recognized:
            query = f"{recognized.artist} - {recognized.title}"
            try:
                await status_msg.edit_text(
                    f"🎵 <b>Shazam aniqladi:</b> {html.escape(query)}\n"
                    "⏳ <i>To'liq musiqa tayyorlanmoqda...</i>"
                )
            except TelegramBadRequest:
                pass
            await _run_search(
                message=message,
                query=query,
                lang=lang,
                db=db,
                music_api=music_api,
                config=config,
                downloader=downloader,
                auto_send_first=True,
                status_msg=status_msg,
            )
            return

        # 2. Shazam topmasa — foydalanuvchi golosni bosib qo'shiq/ijrochi nomini gapirgan bo'lishi mumkin
        try:
            await status_msg.edit_text(
                "🗣 <b>Ovoz matnga o'girilmoqda...</b>\n"
                "🔎 <i>Aytilgan qo'shiq yoki ijrochi qidirilmoqda...</i>"
            )
        except TelegramBadRequest:
            pass

        spoken_query = await transcribe_voice_query(local_path, lang=lang)
        if spoken_query:
            try:
                await status_msg.edit_text(
                    f"🎙 <b>Eshitildi:</b> «{html.escape(spoken_query)}»\n"
                    "🔎 <i>Musiqalar qidirilmoqda...</i>"
                )
            except TelegramBadRequest:
                pass
            await _run_search(
                message=message,
                query=spoken_query,
                lang=lang,
                db=db,
                music_api=music_api,
                config=config,
                downloader=downloader,
                auto_send_first=True,
                status_msg=status_msg,
            )
            return

        await status_msg.edit_text(
            "😔 <b>Ovozdan qo'shiq yoki gap aniq ajratib bo'lmadi.</b>\n\n"
            "💡 <i>Maslahat:</i>\n"
            "• Musiqa yangrayotgan karnayga yaqinroq tutib 5–10 soniya golos yozing;\n"
            "• Yoki golosda qo'shiqchi/qo'shiq nomini aniqroq ayting (masalan: <i>«Yulduz Usmonova Muhabbat»</i>)."
        )
    except Exception as exc:
        logger.exception("Voice recognition xatosi: %s", exc)
        try:
            await status_msg.edit_text(t(lang, "error_unknown"))
        except TelegramBadRequest:
            pass
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@router.message(F.voice)
async def handle_voice_search(
    message: Message,
    db: Database,
    music_api: MusicAPIService,
    downloader: AudioDownloader,
    config: Config,
) -> None:
    """Golos (voice) bosib musiqa qo'yilganda yoki aytilganda musiqani topib beradi."""
    await _handle_voice_or_videonote(
        message=message,
        file_id=message.voice.file_id,
        ext="ogg",
        db=db,
        music_api=music_api,
        downloader=downloader,
        config=config,
    )


@router.message(F.video_note)
async def handle_videonote_search(
    message: Message,
    db: Database,
    music_api: MusicAPIService,
    downloader: AudioDownloader,
    config: Config,
) -> None:
    """Dumaloq video (video_note) yuborilganda Shazam orqali musiqani topadi."""
    await _handle_voice_or_videonote(
        message=message,
        file_id=message.video_note.file_id,
        ext="mp4",
        db=db,
        music_api=music_api,
        downloader=downloader,
        config=config,
    )


@router.message(F.audio)
async def handle_audio_search(
    message: Message,
    db: Database,
    music_api: MusicAPIService,
    downloader: AudioDownloader,
    config: Config,
) -> None:
    """Audio tashlanganda Shazam yoki nomi/ijrochisi bo'yicha to'liq trekni topadi."""
    lang = await db.get_user_language(message.from_user.id) or "uz"
    audio = message.audio

    # Kichikroq audioni avval Shazam orqali tekshiramiz (masalan, qirqilgan/nomsiz audio bo'lsa)
    if audio.file_size and audio.file_size <= 25 * 1024 * 1024:
        status_msg = await message.answer("🎧 <b>Audio tahlil qilinmoqda...</b>")
        temp_dir = tempfile.mkdtemp(prefix="vmuzik_aud_")
        try:
            tg_file = await message.bot.get_file(audio.file_id)
            local_path = Path(temp_dir) / "audio.mp3"
            await message.bot.download_file(tg_file.file_path, destination=local_path)
            recognized = await recognize_song_from_file(local_path)
            if recognized:
                query = f"{recognized.artist} - {recognized.title}"
                await _run_search(
                    message=message,
                    query=query,
                    lang=lang,
                    db=db,
                    music_api=music_api,
                    config=config,
                    downloader=downloader,
                    auto_send_first=True,
                    status_msg=status_msg,
                )
                return
        except Exception as exc:
            logger.debug("Audio Shazam fallback error: %s", exc)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)
        try:
            await status_msg.delete()
        except TelegramBadRequest:
            pass

    query = (audio.performer or audio.title or audio.file_name or "").strip()
    for ext in (".mp3", ".m4a", ".ogg", ".wav", ".flac"):
        if query.lower().endswith(ext):
            query = query[: -len(ext)].strip()

    if not query:
        await message.answer(t(lang, "empty_query"))
        return

    await _run_search(message, query, lang, db, music_api, config)


@router.callback_query(F.data == "noop")
async def handle_noop(callback: CallbackQuery) -> None:
    """Sahifa raqami tugmasi bosilganda hech narsa qilmaydi."""
    await callback.answer()


@router.callback_query(F.data.startswith("listen:"))
async def handle_listen_track(
    callback: CallbackQuery,
    db: Database,
    downloader: AudioDownloader,
) -> None:
    """Tanlangan qo'shiqning to'liq audiosini yuboradi."""
    lang = await db.get_user_language(callback.from_user.id) or "uz"

    try:
        _, search_id, idx_str = callback.data.split(":", 2)
        track_idx = int(idx_str)
    except ValueError:
        await callback.answer(t(lang, "error_unknown"), show_alert=True)
        return

    cached = _get_search(search_id)
    if not cached:
        await callback.answer(t(lang, "search_expired"), show_alert=True)
        return

    _, all_tracks, _ = cached
    if track_idx < 0 or track_idx >= len(all_tracks):
        await callback.answer(t(lang, "no_more_results"), show_alert=True)
        return

    track = all_tracks[track_idx]
    player_kb = audio_player_keyboard(lang, search_id, track_idx)
    await callback.answer("🎵")
    await _send_full_track(
        target_message=callback.message,
        track=track,
        lang=lang,
        db=db,
        downloader=downloader,
        player_kb=player_kb,
        show_status=True,
    )


@router.callback_query(F.data.startswith("dl_all:"))
async def handle_download_all_page(
    callback: CallbackQuery,
    db: Database,
    downloader: AudioDownloader,
    config: Config,
) -> None:
    """Joriy sahifadagi barcha qo'shiqlarni ketma-ket to'liq holda yuboradi."""
    lang = await db.get_user_language(callback.from_user.id) or "uz"

    try:
        _, search_id, offset_str = callback.data.split(":", 2)
        offset = int(offset_str)
    except ValueError:
        await callback.answer(t(lang, "error_unknown"), show_alert=True)
        return

    cached = _get_search(search_id)
    if not cached:
        await callback.answer(t(lang, "search_expired"), show_alert=True)
        return

    _, all_tracks, video_uid = cached
    per_page = min(5, config.results_per_page) if video_uid else config.results_per_page
    page_tracks = all_tracks[offset : offset + per_page]
    if not page_tracks:
        await callback.answer(t(lang, "no_more_results"), show_alert=True)
        return

    await callback.answer("📦")
    total = len(page_tracks)
    progress_msg = await callback.message.answer(
        t(
            lang,
            "batch_progress",
            current=1,
            total=total,
            artist=html.escape(page_tracks[0].artist),
            title=html.escape(page_tracks[0].title),
        )
    )

    # Bir vaqtda 3 tagacha qo'shiqni parallel yuklab, tartib bilan tez yuboramiz
    sem = asyncio.Semaphore(3)

    async def _prepare_cached_or_download(track: TrackInfo):
        cache_key = downloader.cache_key(track.artist, track.title)
        cached_id = track.cached_file_id or downloader.get_cached_file_id(track.artist, track.title)
        if cached_id:
            return ("cached", cached_id, track.duration_sec, None, None)
        db_cached = await db.get_cached_audio(cache_key)
        if db_cached:
            downloader.save_file_id(track.artist, track.title, db_cached[0])
            return ("cached", db_cached[0], db_cached[1] or track.duration_sec, None, None)
        async with sem:
            try:
                files, tdir, meta = await downloader.download_parts(
                    track.artist, track.title, source_url=track.source_url
                )
                return ("files", files, meta.get("duration") or track.duration_sec, tdir, meta)
            except Exception:
                return ("error", None, None, None, None)

    prep_tasks = [asyncio.create_task(_prepare_cached_or_download(tr)) for tr in page_tracks]

    sent_count = 0
    for i, (track, task) in enumerate(zip(page_tracks, prep_tasks)):
        if i > 0:
            try:
                await progress_msg.edit_text(
                    t(
                        lang,
                        "batch_progress",
                        current=i + 1,
                        total=total,
                        artist=html.escape(track.artist),
                        title=html.escape(track.title),
                    )
                )
            except TelegramBadRequest:
                pass

        player_kb = audio_player_keyboard(lang, search_id, offset + i)
        kind, payload, dur_val, tdir, _meta = await task
        try:
            if kind == "cached":
                ok = await _send_full_track(
                    target_message=callback.message,
                    track=track,
                    lang=lang,
                    db=db,
                    downloader=downloader,
                    player_kb=player_kb,
                    show_status=False,
                )
            elif kind == "files" and payload:
                dur_int = int(dur_val) if dur_val else None
                dur_text = _fmt_duration(dur_int, track.duration_str or "—")
                cap = t(
                    lang,
                    "audio_caption",
                    title=html.escape(track.title),
                    artist=html.escape(track.artist),
                    genre=html.escape(track.genre or t(lang, "unknown_genre")),
                    year=html.escape(track.year or t(lang, "unknown_year")),
                    duration=html.escape(dur_text),
                )
                thumb = URLInputFile(track.artwork_url) if track.artwork_url else None
                total_parts = len(payload)
                first_sent = None
                for pidx, fpath in enumerate(payload, start=1):
                    pnote = f"\n📦 <i>Qism {pidx}/{total_parts}</i>" if total_parts > 1 else ""
                    pkb = player_kb if pidx == total_parts else None
                    while True:
                        try:
                            sent = await callback.message.answer_audio(
                                audio=FSInputFile(fpath),
                                title=track.title if total_parts == 1 else f"{track.title} ({pidx}/{total_parts})",
                                performer=track.artist,
                                duration=dur_int if total_parts == 1 else None,
                                thumbnail=thumb,
                                caption=cap + pnote,
                                reply_markup=pkb,
                                request_timeout=300,
                            )
                            break
                        except TelegramRetryAfter as exc:
                            await asyncio.sleep(exc.retry_after + 1)
                        except TelegramBadRequest:
                            sent = await callback.message.answer_audio(
                                audio=FSInputFile(fpath),
                                title=track.title if total_parts == 1 else f"{track.title} ({pidx}/{total_parts})",
                                performer=track.artist,
                                duration=dur_int if total_parts == 1 else None,
                                caption=cap + pnote,
                                reply_markup=pkb,
                                request_timeout=300,
                            )
                            break
                    if first_sent is None:
                        first_sent = sent
                if total_parts == 1 and first_sent and first_sent.audio:
                    ckey = downloader.cache_key(track.artist, track.title)
                    downloader.save_file_id(track.artist, track.title, first_sent.audio.file_id)
                    await db.save_cached_audio(ckey, first_sent.audio.file_id, dur_int)
                ok = True
            else:
                ok = False
        finally:
            if tdir:
                shutil.rmtree(tdir, ignore_errors=True)
        if ok:
            sent_count += 1

    try:
        await progress_msg.edit_text(
            t(lang, "batch_done", sent=sent_count, total=total)
        )
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("artist:"))
async def handle_artist_tracks(
    callback: CallbackQuery,
    db: Database,
    music_api: MusicAPIService,
    config: Config,
) -> None:
    """Audio ostidagi 'Shu ijrochining qo'shiqlari' tugmasi bosilganda qidiradi."""
    lang = await db.get_user_language(callback.from_user.id) or "uz"

    try:
        _, search_id, idx_str = callback.data.split(":", 2)
        track_idx = int(idx_str)
    except ValueError:
        await callback.answer(t(lang, "error_unknown"), show_alert=True)
        return

    cached = _get_search(search_id)
    if not cached:
        await callback.answer(t(lang, "search_expired"), show_alert=True)
        return

    _, all_tracks, _ = cached
    if track_idx < 0 or track_idx >= len(all_tracks):
        await callback.answer(t(lang, "no_more_results"), show_alert=True)
        return

    artist_query = all_tracks[track_idx].artist
    await callback.answer("👤")
    await _run_search(callback.message, artist_query, lang, db, music_api, config)


@router.callback_query(F.data.startswith("karaoke:"))
async def handle_track_karaoke(
    callback: CallbackQuery,
    db: Database,
    downloader: AudioDownloader,
) -> None:
    """Qidirilgan qo'shiqning Karaoke (instrumental minus) versiyasini yaratib yuboradi."""
    lang = await db.get_user_language(callback.from_user.id) or "uz"

    if not KARAOKE_AVAILABLE:
        await callback.answer(t(lang, "karaoke_error"), show_alert=True)
        return

    try:
        _, search_id, idx_str = callback.data.split(":", 2)
        track_idx = int(idx_str)
    except ValueError:
        await callback.answer(t(lang, "error_unknown"), show_alert=True)
        return

    cached = _get_search(search_id)
    if not cached:
        await callback.answer(t(lang, "search_expired"), show_alert=True)
        return

    _, all_tracks, _ = cached
    if track_idx < 0 or track_idx >= len(all_tracks):
        await callback.answer(t(lang, "no_more_results"), show_alert=True)
        return

    track = all_tracks[track_idx]
    karaoke_key = f"karaoke::{downloader.cache_key(track.artist, track.title)}"
    caption = t(
        lang,
        "karaoke_caption",
        title=html.escape(track.title),
        artist=html.escape(track.artist),
    )

    db_cached = await db.get_cached_audio(karaoke_key)
    if db_cached:
        file_id, dur = db_cached
        try:
            await callback.message.answer_audio(
                audio=file_id,
                title=f"{track.title} (Karaoke)",
                performer=track.artist,
                duration=dur,
                caption=caption,
            )
            await callback.answer("🎤")
            return
        except TelegramBadRequest:
            pass

    await callback.answer("🎤")
    status_msg = await callback.message.answer(
        t(
            lang,
            "karaoke_loading",
            artist=html.escape(track.artist),
            title=html.escape(track.title),
        )
    )

    audio_tmp: str | None = None
    karaoke_tmp: str | None = None
    try:
        await callback.message.bot.send_chat_action(
            callback.message.chat.id, ChatAction.UPLOAD_VOICE
        )
        files, audio_tmp, dl_meta = await downloader.download_parts(
            track.artist,
            track.title,
            source_url=track.source_url,
        )
        instrumental, _, karaoke_tmp = await make_karaoke(files[0])
        dur_s = dl_meta.get("duration") or track.duration_sec
        dur_int = int(dur_s) if dur_s else None

        thumb = URLInputFile(track.artwork_url) if track.artwork_url else None
        try:
            sent = await callback.message.answer_audio(
                audio=FSInputFile(instrumental),
                title=f"{track.title} (Karaoke)",
                performer=track.artist,
                duration=dur_int,
                thumbnail=thumb,
                caption=caption,
                request_timeout=300,
            )
        except TelegramBadRequest:
            sent = await callback.message.answer_audio(
                audio=FSInputFile(instrumental),
                title=f"{track.title} (Karaoke)",
                performer=track.artist,
                duration=dur_int,
                caption=caption,
                request_timeout=300,
            )

        if sent.audio:
            await db.save_cached_audio(karaoke_key, sent.audio.file_id, dur_int)

        try:
            await status_msg.delete()
        except TelegramBadRequest:
            pass
    except (AudioDownloadError, KaraokeError, Exception) as exc:
        logger.warning("Track karaoke xatosi: %s", exc)
        try:
            await status_msg.edit_text(t(lang, "karaoke_error"))
        except TelegramBadRequest:
            pass
    finally:
        if audio_tmp:
            shutil.rmtree(audio_tmp, ignore_errors=True)
        if karaoke_tmp:
            shutil.rmtree(karaoke_tmp, ignore_errors=True)


@router.callback_query(F.data.startswith(("page:", "more:")))
async def handle_page_results(
    callback: CallbackQuery,
    db: Database,
    config: Config,
) -> None:
    """Sahifalar o'rtasida o'tish (xabarni joyida yangilaydi)."""
    lang = await db.get_user_language(callback.from_user.id) or "uz"

    try:
        _, search_id, offset_str = callback.data.split(":", 2)
        offset = max(0, int(offset_str))
    except ValueError:
        await callback.answer(t(lang, "error_unknown"), show_alert=True)
        return

    cached = _get_search(search_id)
    if not cached:
        await callback.answer(t(lang, "search_expired"), show_alert=True)
        return

    query, all_tracks, video_uid = cached
    per_page = min(5, config.results_per_page) if video_uid else config.results_per_page
    page_tracks = all_tracks[offset : offset + per_page]

    if not page_tracks:
        await callback.answer(t(lang, "no_more_results"), show_alert=True)
        return

    bot_username = await _get_bot_username(callback.bot)

    text = _format_results_text(
        tracks=page_tracks,
        query=query,
        start_idx=offset + 1,
        total=len(all_tracks),
        lang=lang,
        bot_username=bot_username,
    )
    kb = tracks_keyboard(
        tracks=page_tracks,
        start_idx=offset + 1,
        lang=lang,
        search_id=search_id,
        offset=offset,
        per_page=per_page,
        total=len(all_tracks),
        video_uid=video_uid,
    )

    try:
        await callback.message.edit_text(text, reply_markup=kb, disable_web_page_preview=True)
    except TelegramBadRequest:
        await callback.message.answer(text, reply_markup=kb, disable_web_page_preview=True)
    await callback.answer()


@router.message()
async def handle_non_text(message: Message, db: Database) -> None:
    """Matn va audio bo'lmagan xabarlar (stiker, rasm va h.k.) uchun tushunarli javob."""
    lang = await db.get_user_language(message.from_user.id)
    if lang is None:
        await message.answer(
            t("uz", "select_lang_first"),
            reply_markup=language_keyboard(),
        )
        return
    await message.answer(t(lang, "empty_query"))
