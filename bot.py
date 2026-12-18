import os
import asyncio
import logging

from aiogram import BaseMiddleware, Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import ErrorEvent, TelegramObject, Update

from config import load_config
from database import Database
from handlers import start_router, add_music_router, link_router, search_router
from services import MusicAPIService, AudioDownloader


class UserTrackerMiddleware(BaseMiddleware):
    """Botga kirgan har bir foydalanuvchini avtomatik bazada qayd etadi."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def __call__(self, handler, event: TelegramObject, data: dict):
        user = None
        if isinstance(event, Update):
            if event.message and event.message.from_user:
                user = event.message.from_user
            elif event.callback_query and event.callback_query.from_user:
                user = event.callback_query.from_user
        if user and not user.is_bot:
            try:
                await self.db.touch_user(
                    user_id=user.id,
                    first_name=user.first_name or "",
                    username=user.username or "",
                    count_request=True,
                )
            except Exception as exc:
                logger.debug("User tracker error: %s", exc)
        return await handler(event, data)


# Loglash sozlamalari
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


async def main() -> None:
    """Botni sozlaydi, bazani ishga tushiradi va pollingni boshlaydi."""
    config = load_config()

    proxy_url = os.getenv("HTTPS_PROXY") or os.getenv("https_proxy")
    local_api_url = os.getenv("TELEGRAM_API_URL", "").strip()
    if local_api_url:
        session = AiohttpSession(
            proxy=proxy_url,
            api=TelegramAPIServer.from_base(local_api_url),
        )
        logger.info("Lokal Telegram Bot API ulandi: %s", local_api_url)
    else:
        session = AiohttpSession(proxy=proxy_url) if proxy_url else AiohttpSession()

    db = Database(config.db_path)
    await db.init()

    music_api = MusicAPIService(config)
    downloader = AudioDownloader()

    bot = Bot(
        token=config.bot_token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp.update.outer_middleware(UserTrackerMiddleware(db))

    # Dependency injection: handlerlarga db, music_api, downloader va config uzatiladi
    dp["db"] = db
    dp["music_api"] = music_api
    dp["downloader"] = downloader
    dp["config"] = config

    # Routerlarni ulash (tartib muhim: start > add_music > link > search)
    dp.include_router(start_router)
    dp.include_router(add_music_router)
    dp.include_router(link_router)
    dp.include_router(search_router)

    @dp.errors()
    async def global_error_handler(event: ErrorEvent) -> bool:
        logger.exception("Handler xatosi ushlandi: %s", event.exception)
        return True

    logger.info("Musiqa qidiruv boti ishga tushmoqda...")
    try:
        while True:
            try:
                await bot.delete_webhook(drop_pending_updates=True)
                await dp.start_polling(bot, polling_timeout=30)
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Polling uzildi (%s), 5 soniyadan so'ng qayta ulaniladi...", exc)
                await asyncio.sleep(5)
    finally:
        await music_api.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
