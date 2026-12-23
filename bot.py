import asyncio
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import shutil
import tempfile
import time

from aiogram import BaseMiddleware, Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, ErrorEvent, TelegramObject, Update
from aiohttp import web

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


# Loglash sozlamalari (30 kunlik barqarorlik uchun aylantiriladigan log fayl)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler(
            "vmuzik_runtime.log",
            maxBytes=2 * 1024 * 1024,
            backupCount=2,
            encoding="utf-8",
        ),
    ],
)
logger = logging.getLogger(__name__)


def _cleanup_stale_temp_and_logs() -> None:
    """Eski vaqtinchalik papkalar va katta log fayllarni tozalab, disk to'lishini oldini oladi."""
    tmp_root = Path(tempfile.gettempdir())
    cutoff = time.time() - 7200  # 2 soatdan eski papkalar
    for p in tmp_root.glob("vmuzik_*"):
        try:
            if p.is_dir() and p.stat().st_mtime < cutoff:
                shutil.rmtree(p, ignore_errors=True)
        except Exception:
            pass

    for log_name in ("bot.err.log", "bot.log"):
        lp = Path(log_name)
        try:
            if lp.is_file() and lp.stat().st_size > 4 * 1024 * 1024:
                lines = lp.read_text(encoding="utf-8", errors="replace").splitlines()[-500:]
                lp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        except Exception:
            pass


async def _periodic_maintenance(db: Database, music_api: MusicAPIService) -> None:
    """Har 6 soatda kesh, vaqtinchalik fayllar va bazani tozalab turadi (30+ kun ishlashi uchun)."""
    while True:
        try:
            await asyncio.to_thread(_cleanup_stale_temp_and_logs)
            music_api.cache.clear_expired()
            await db.maintenance()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Maintenance xatosi: %s", exc)
        await asyncio.sleep(6 * 3600)


async def _setup_bot_commands(bot: Bot) -> None:
    """Telegram menyu tugmasiga chiroyli buyruqlar ro'yxatini o'rnatadi."""
    try:
        await bot.set_my_commands([
            BotCommand(command="start", description="🏠 Bosh menyu"),
            BotCommand(command="top", description="🔥 Top xitlar (Mashhur qo'shiqlar)"),
            BotCommand(command="favorites", description="❤️ Sevimlilarim"),
            BotCommand(command="language", description="🌐 Tilni o'zgartirish"),
            BotCommand(command="help", description="ℹ️ Yordam va qo'llanma"),
        ])
    except Exception as exc:
        logger.debug("Bot commands sozlashda xato: %s", exc)


async def _start_health_server() -> web.AppRunner | None:
    """Render/Koyeb/HF kabi bepul bulut platformalar uchun ixtiyoriy HTTP healthcheck."""
    port_raw = os.getenv("PORT", "").strip()
    if not port_raw.isdigit():
        return None
    app = web.Application()

    async def _health(_request):
        return web.Response(text="V.Muzik bot is running!")

    app.router.add_get("/", _health)
    app.router.add_get("/health", _health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", int(port_raw))
    await site.start()
    logger.info("Healthcheck HTTP server %s-portda ishga tushdi.", port_raw)
    return runner


async def main() -> None:
    """Botni sozlaydi, bazani ishga tushiradi va uzluksiz pollingni boshlaydi."""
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

    health_runner = await _start_health_server()
    maintenance_task = asyncio.create_task(_periodic_maintenance(db, music_api))
    logger.info("Musiqa qidiruv boti ishga tushmoqda...")
    try:
        while True:
            try:
                await bot.delete_webhook(drop_pending_updates=True)
                await _setup_bot_commands(bot)
                await dp.start_polling(bot, polling_timeout=30)
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Polling uzildi (%s), 5 soniyadan so'ng qayta ulaniladi...", exc)
                await asyncio.sleep(5)
    finally:
        maintenance_task.cancel()
        if health_runner:
            await health_runner.cleanup()
        await music_api.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
