from aiogram.types import ReplyKeyboardMarkup, KeyboardButton
from locales import t


def main_menu_keyboard(lang: str) -> ReplyKeyboardMarkup:
    """Asosiy menyu tugmalari (zamonaviy 2 ustunli ko'rinish)."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text=t(lang, "menu_search")),
                KeyboardButton(text=t(lang, "menu_top")),
            ],
            [
                KeyboardButton(text=t(lang, "menu_favorites")),
                KeyboardButton(text=t(lang, "menu_add")),
            ],
            [
                KeyboardButton(text=t(lang, "menu_library")),
                KeyboardButton(text=t(lang, "menu_lang")),
            ],
            [
                KeyboardButton(text=t(lang, "menu_help")),
            ],
        ],
        resize_keyboard=True,
    )
