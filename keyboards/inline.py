from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from locales import t
from services.music_api import TrackInfo


def language_keyboard() -> InlineKeyboardMarkup:
    """3 ta tilni tanlash uchun inline tugmalar."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🇺🇿 O'zbekcha", callback_data="lang:uz"),
                InlineKeyboardButton(text="🇷🇺 Русский", callback_data="lang:ru"),
                InlineKeyboardButton(text="🇬🇧 English", callback_data="lang:en"),
            ]
        ]
    )


def tracks_keyboard(
    tracks: list[TrackInfo],
    start_idx: int,
    lang: str,
    search_id: str,
    offset: int,
    per_page: int,
    total: int,
    video_uid: str | None = None,
) -> InlineKeyboardMarkup:
    """
    Zamonaviy ixcham tugmalar (Instagram bot uslubida):
    - [ 1 ] [ 2 ] [ 3 ] [ 4 ] [ 5 ] raqamli tezkor tugmalar
    - [ 🎞 Video ] (havola bo'lsa) va [ 📦 Barchasi ]
    - Sahifalash [ ⬅️ Oldingi ] [ 📄 1/4 ] [ Keyingi ➡️ ]
    """
    rows: list[list[InlineKeyboardButton]] = []

    # 1..5 raqamli tugmalar qatori (ko'pi bilan 5 ta bitta qatorda)
    num_row: list[InlineKeyboardButton] = []
    for i, _track in enumerate(tracks, start=start_idx):
        num_row.append(
            InlineKeyboardButton(
                text=str(i),
                callback_data=f"listen:{search_id}:{i - 1}",
            )
        )
        if len(num_row) == 5:
            rows.append(num_row)
            num_row = []
    if num_row:
        rows.append(num_row)

    action_row: list[InlineKeyboardButton] = []
    if video_uid:
        action_row.append(
            InlineKeyboardButton(
                text="🎞 Video",
                callback_data=f"lnk_video:{video_uid}",
            )
        )
    if len(tracks) > 1:
        action_row.append(
            InlineKeyboardButton(
                text=t(lang, "btn_download_all", count=len(tracks)),
                callback_data=f"dl_all:{search_id}:{offset}",
            )
        )
    if action_row:
        rows.append(action_row)

    total_pages = max(1, (total + per_page - 1) // per_page)
    current_page = (offset // per_page) + 1
    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if offset > 0:
            prev_offset = max(0, offset - per_page)
            nav_row.append(
                InlineKeyboardButton(
                    text=t(lang, "btn_prev"),
                    callback_data=f"page:{search_id}:{prev_offset}",
                )
            )
        nav_row.append(
            InlineKeyboardButton(
                text=f"📄 {current_page}/{total_pages}",
                callback_data="noop",
            )
        )
        if offset + len(tracks) < total:
            nav_row.append(
                InlineKeyboardButton(
                    text=t(lang, "btn_next"),
                    callback_data=f"page:{search_id}:{offset + per_page}",
                )
            )
        rows.append(nav_row)

    rows.append([
        InlineKeyboardButton(text=t(lang, "btn_main_menu"), callback_data="main_menu")
    ])

    return InlineKeyboardMarkup(inline_keyboard=rows)


def audio_player_keyboard(
    lang: str, search_id: str, track_idx: int
) -> InlineKeyboardMarkup:
    """Yuborilgan audio ostidagi zamonaviy boshqaruv tugmalari."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t(lang, "btn_karaoke"),
                    callback_data=f"karaoke:{search_id}:{track_idx}",
                ),
                InlineKeyboardButton(
                    text=t(lang, "btn_save_fav"),
                    callback_data=f"fav:{search_id}:{track_idx}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t(lang, "btn_artist_tracks"),
                    callback_data=f"artist:{search_id}:{track_idx}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t(lang, "btn_replay"),
                    callback_data=f"listen:{search_id}:{track_idx}",
                ),
                InlineKeyboardButton(
                    text=t(lang, "btn_main_menu"),
                    callback_data="main_menu",
                ),
            ],
        ]
    )


def favorites_keyboard(
    tracks: list[dict],
    lang: str,
    offset: int,
    total: int,
    page_size: int = 8,
) -> InlineKeyboardMarkup:
    """Sevimli musiqalar ro'yxati uchun inline tugmalar."""
    rows: list[list[InlineKeyboardButton]] = []
    for tr in tracks:
        label = f"❤️ {tr['artist']} — {tr['title']}"
        if len(label) > 36:
            label = label[:33] + "…"
        rows.append(
            [InlineKeyboardButton(text=label, callback_data=f"fav_play:{tr['id']}")]
        )

    footer: list[InlineKeyboardButton] = []
    if offset + len(tracks) < total:
        footer.append(
            InlineKeyboardButton(
                text=t(lang, "btn_more"),
                callback_data=f"fav_more:{offset + page_size}",
            )
        )
    footer.append(
        InlineKeyboardButton(text=t(lang, "btn_main_menu"), callback_data="main_menu")
    )
    rows.append(footer)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def favorite_track_keyboard(fav_id: int, lang: str) -> InlineKeyboardMarkup:
    """Sevimli audio ostidagi tugmalar."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t(lang, "btn_delete"),
                    callback_data=f"fav_del:{fav_id}",
                ),
                InlineKeyboardButton(
                    text=t(lang, "btn_main_menu"),
                    callback_data="main_menu",
                ),
            ]
        ]
    )


def cancel_keyboard(lang: str) -> InlineKeyboardMarkup:
    """Bekor qilish tugmasi."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t(lang, "btn_cancel"), callback_data="cancel_add")]
        ]
    )


def keep_or_cancel_keyboard(lang: str) -> InlineKeyboardMarkup:
    """Joriy nom/ijrochini qoldirish yoki bekor qilish tugmalari."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t(lang, "btn_keep_auto"), callback_data="add_keep_auto"
                )
            ],
            [
                InlineKeyboardButton(
                    text=t(lang, "btn_cancel"), callback_data="cancel_add"
                )
            ],
        ]
    )


def library_keyboard(
    tracks: list[dict],
    lang: str,
    offset: int,
    total: int,
    page_size: int = 8,
) -> InlineKeyboardMarkup:
    """Saqlangan musiqalar ro'yxati uchun inline tugmalar."""
    rows: list[list[InlineKeyboardButton]] = []
    for tr in tracks:
        title = tr["title"]
        artist = tr["artist"]
        label = f"🎵 {title} — {artist}"
        if len(label) > 36:
            label = label[:33] + "..."
        rows.append(
            [InlineKeyboardButton(text=label, callback_data=f"lib_play:{tr['id']}")]
        )

    footer: list[InlineKeyboardButton] = []
    if offset + len(tracks) < total:
        footer.append(
            InlineKeyboardButton(
                text=t(lang, "btn_more"),
                callback_data=f"lib_more:{offset + page_size}",
            )
        )
    footer.append(
        InlineKeyboardButton(text=t(lang, "btn_main_menu"), callback_data="main_menu")
    )
    rows.append(footer)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def custom_track_keyboard(
    track_id: int, can_delete: bool, lang: str
) -> InlineKeyboardMarkup:
    """Saqlangan audio ostidagi tugmalar."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=t(lang, "btn_karaoke"),
                callback_data=f"lib_karaoke:{track_id}",
            )
        ]
    ]
    row: list[InlineKeyboardButton] = []
    if can_delete:
        row.append(
            InlineKeyboardButton(
                text=t(lang, "btn_delete"),
                callback_data=f"lib_del:{track_id}",
            )
        )
    row.append(
        InlineKeyboardButton(text=t(lang, "btn_main_menu"), callback_data="main_menu")
    )
    rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)
