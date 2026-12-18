import html
import logging
import shutil
import tempfile
from pathlib import Path

from aiogram import Router, F
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, CallbackQuery, FSInputFile

from database import Database
from keyboards import (
    language_keyboard,
    main_menu_keyboard,
    cancel_keyboard,
    keep_or_cancel_keyboard,
    library_keyboard,
    custom_track_keyboard,
)
from locales import t, SUPPORTED_LANGUAGES
from services.karaoke import make_karaoke, KaraokeError, KARAOKE_AVAILABLE

logger = logging.getLogger(__name__)
router = Router()

# Barcha tillardagi menyu tugmalari matnlari
ADD_BUTTON_TEXTS = {t(lang, "menu_add") for lang in SUPPORTED_LANGUAGES}
LIB_BUTTON_TEXTS = {t(lang, "menu_library") for lang in SUPPORTED_LANGUAGES}


class AddMusicState(StatesGroup):
    """Musiqa qo'shish bosqichlari (FSM)."""
    waiting_audio = State()
    waiting_title = State()
    waiting_artist = State()


@router.message(F.text.in_(ADD_BUTTON_TEXTS))
async def start_add_music(message: Message, state: FSMContext, db: Database) -> None:
    """➕ Musiqa qo'shish tugmasi bosilganda jarayonni boshlaydi."""
    lang = await db.get_user_language(message.from_user.id)
    if lang is None:
        await message.answer(t("uz", "select_lang_first"), reply_markup=language_keyboard())
        return

    await state.clear()
    await state.set_state(AddMusicState.waiting_audio)
    await message.answer(t(lang, "add_send_audio"), reply_markup=cancel_keyboard(lang))


@router.callback_query(F.data == "cancel_add")
async def cancel_add_music(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    """Musiqa qo'shishni bekor qiladi."""
    lang = await db.get_user_language(callback.from_user.id) or "uz"
    await state.clear()
    await callback.message.edit_text(t(lang, "add_cancelled"))
    await callback.message.answer(
        t(lang, "main_menu_text"), reply_markup=main_menu_keyboard(lang)
    )
    await callback.answer()


@router.message(AddMusicState.waiting_audio, F.audio)
async def receive_audio_for_add(
    message: Message, state: FSMContext, db: Database
) -> None:
    """1-bosqich: Audio faylni qabul qilib, nomini so'raydi."""
    lang = await db.get_user_language(message.from_user.id) or "uz"
    audio = message.audio

    auto_title = (audio.title or audio.file_name or "Noma'lum").strip()
    auto_artist = (audio.performer or "Noma'lum").strip()

    await state.update_data(
        file_id=audio.file_id,
        auto_title=auto_title,
        auto_artist=auto_artist,
    )
    await state.set_state(AddMusicState.waiting_title)
    await message.answer(
        t(lang, "add_send_title", auto_title=html.escape(auto_title)),
        reply_markup=keep_or_cancel_keyboard(lang),
    )


@router.message(AddMusicState.waiting_audio)
async def invalid_audio_for_add(message: Message, db: Database) -> None:
    """Audio o'rniga boshqa xabar yuborilsa ogohlantiradi."""
    lang = await db.get_user_language(message.from_user.id) or "uz"
    await message.answer(t(lang, "add_not_audio"), reply_markup=cancel_keyboard(lang))


@router.callback_query(F.data == "add_keep_auto", AddMusicState.waiting_title)
async def keep_auto_title(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    """Joriy qo'shiq nomini o'zgarishsiz qoldiradi."""
    lang = await db.get_user_language(callback.from_user.id) or "uz"
    data = await state.get_data()
    await state.update_data(title=data["auto_title"])
    await state.set_state(AddMusicState.waiting_artist)
    await callback.message.edit_text(
        t(lang, "add_send_artist", auto_artist=html.escape(data["auto_artist"])),
        reply_markup=keep_or_cancel_keyboard(lang),
    )
    await callback.answer()


@router.message(AddMusicState.waiting_title, F.text)
async def receive_title_for_add(
    message: Message, state: FSMContext, db: Database
) -> None:
    """2-bosqich: Yangi qo'shiq nomini saqlab, ijrochini so'raydi."""
    lang = await db.get_user_language(message.from_user.id) or "uz"
    data = await state.get_data()
    await state.update_data(title=message.text.strip())
    await state.set_state(AddMusicState.waiting_artist)
    await message.answer(
        t(lang, "add_send_artist", auto_artist=html.escape(data["auto_artist"])),
        reply_markup=keep_or_cancel_keyboard(lang),
    )


async def _finish_add_music(
    target_msg: Message,
    user_id: int,
    state: FSMContext,
    db: Database,
    lang: str,
    artist: str,
) -> None:
    """Musiqani bazaga yozadi va natijani ko'rsatadi."""
    data = await state.get_data()
    title = data["title"]
    file_id = data["file_id"]

    track_id = await db.add_custom_track(
        title=title,
        artist=artist,
        file_id=file_id,
        added_by=user_id,
    )
    await state.clear()

    await target_msg.answer(
        t(
            lang,
            "add_saved",
            title=html.escape(title),
            artist=html.escape(artist),
            track_id=track_id,
        ),
        reply_markup=main_menu_keyboard(lang),
    )


@router.callback_query(F.data == "add_keep_auto", AddMusicState.waiting_artist)
async def keep_auto_artist(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    """Joriy ijrochi ismini qoldirib, musiqani saqlaydi."""
    lang = await db.get_user_language(callback.from_user.id) or "uz"
    data = await state.get_data()
    await callback.message.delete()
    await _finish_add_music(
        callback.message,
        callback.from_user.id,
        state,
        db,
        lang,
        data["auto_artist"],
    )
    await callback.answer()


@router.message(AddMusicState.waiting_artist, F.text)
async def receive_artist_for_add(
    message: Message, state: FSMContext, db: Database
) -> None:
    """3-bosqich: Ijrochi ismini olib, musiqani bazaga saqlaydi."""
    lang = await db.get_user_language(message.from_user.id) or "uz"
    await _finish_add_music(
        message,
        message.from_user.id,
        state,
        db,
        lang,
        message.text.strip(),
    )


# ───────────────── Saqlangan musiqalar (kutubxona) ─────────────────

@router.message(F.text.in_(LIB_BUTTON_TEXTS))
async def show_library(message: Message, state: FSMContext, db: Database) -> None:
    """🎼 Saqlangan musiqalar ro'yxatini ko'rsatadi."""
    lang = await db.get_user_language(message.from_user.id)
    if lang is None:
        await message.answer(t("uz", "select_lang_first"), reply_markup=language_keyboard())
        return

    await state.clear()
    tracks, total = await db.get_custom_tracks(limit=8, offset=0)
    if not tracks:
        await message.answer(t(lang, "library_empty"), reply_markup=main_menu_keyboard(lang))
        return

    await message.answer(
        t(lang, "library_header", total=total),
        reply_markup=library_keyboard(tracks, lang, offset=0, total=total),
    )


@router.callback_query(F.data.startswith("lib_more:"))
async def library_more(callback: CallbackQuery, db: Database) -> None:
    """Saqlangan musiqalarning keyingi sahifasini ko'rsatadi."""
    lang = await db.get_user_language(callback.from_user.id) or "uz"
    try:
        offset = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer(t(lang, "error_unknown"), show_alert=True)
        return
    tracks, total = await db.get_custom_tracks(limit=8, offset=offset)
    if not tracks:
        await callback.answer(t(lang, "no_more_results"), show_alert=True)
        return

    await callback.message.edit_reply_markup(
        reply_markup=library_keyboard(tracks, lang, offset=offset, total=total)
    )
    await callback.answer()


@router.callback_query(F.data.startswith("lib_play:"))
async def library_play(callback: CallbackQuery, db: Database) -> None:
    """Saqlangan musiqani chatning o'zida audio qilib yuboradi."""
    lang = await db.get_user_language(callback.from_user.id) or "uz"
    try:
        track_id = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer(t(lang, "error_unknown"), show_alert=True)
        return
    tr = await db.get_custom_track(track_id)
    if not tr:
        await callback.answer(t(lang, "no_more_results"), show_alert=True)
        return

    can_delete = tr["added_by"] == callback.from_user.id
    await callback.message.answer_audio(
        audio=tr["file_id"],
        title=tr["title"],
        performer=tr["artist"],
        caption=f"🎵 <b>{html.escape(tr['title'])}</b>\n👤 {html.escape(tr['artist'])}",
        reply_markup=custom_track_keyboard(track_id, can_delete, lang),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("lib_karaoke:"))
async def library_karaoke(callback: CallbackQuery, db: Database) -> None:
    """Kutubxonadagi saqlangan musiqadan Karaoke yaratib beradi."""
    lang = await db.get_user_language(callback.from_user.id) or "uz"
    if not KARAOKE_AVAILABLE:
        await callback.answer(t(lang, "karaoke_error"), show_alert=True)
        return

    try:
        track_id = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer(t(lang, "error_unknown"), show_alert=True)
        return

    tr = await db.get_custom_track(track_id)
    if not tr:
        await callback.answer(t(lang, "no_more_results"), show_alert=True)
        return

    await callback.answer("🎤")
    status = await callback.message.answer(
        t(
            lang,
            "karaoke_loading",
            artist=html.escape(tr["artist"]),
            title=html.escape(tr["title"]),
        )
    )

    src_tmp = tempfile.mkdtemp(prefix="vmuzik_libsrc_")
    karaoke_tmp: str | None = None
    try:
        await callback.message.bot.send_chat_action(
            callback.message.chat.id, ChatAction.UPLOAD_VOICE
        )
        tg_file = await callback.message.bot.get_file(tr["file_id"])
        src_path = Path(src_tmp) / f"lib_{track_id}.mp3"
        await callback.message.bot.download_file(tg_file.file_path, destination=src_path)

        instrumental, _, karaoke_tmp = await make_karaoke(src_path)
        await callback.message.answer_audio(
            audio=FSInputFile(instrumental),
            title=f"{tr['title']} (Karaoke)",
            performer=tr["artist"],
            caption=t(
                lang,
                "karaoke_caption",
                title=html.escape(tr["title"]),
                artist=html.escape(tr["artist"]),
            ),
            request_timeout=300,
        )
        try:
            await status.delete()
        except TelegramBadRequest:
            pass
    except (KaraokeError, Exception) as exc:
        logger.warning("Library karaoke xatosi: %s", exc)
        try:
            await status.edit_text(t(lang, "karaoke_error"))
        except TelegramBadRequest:
            pass
    finally:
        shutil.rmtree(src_tmp, ignore_errors=True)
        if karaoke_tmp:
            shutil.rmtree(karaoke_tmp, ignore_errors=True)


@router.callback_query(F.data.startswith("lib_del:"))
async def library_delete(callback: CallbackQuery, db: Database) -> None:
    """Foydalanuvchi o'zi qo'shgan musiqani bazadan o'chiradi."""
    lang = await db.get_user_language(callback.from_user.id) or "uz"
    try:
        track_id = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer(t(lang, "error_unknown"), show_alert=True)
        return
    deleted = await db.delete_custom_track(track_id, callback.from_user.id)
    if deleted:
        try:
            await callback.message.delete()
        except TelegramBadRequest:
            pass
        await callback.answer(t(lang, "deleted_ok"), show_alert=True)
    else:
        await callback.answer(t(lang, "error_unknown"), show_alert=True)
